"""Virenschutz in Nodvard Shield: Befehle bauen und ClamAV-/Lynis-Ausgaben auswerten."""

from __future__ import annotations

import hashlib
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock

import pytest
from shield_test_helpers import FakeActions
from exec_gate_helpers import ReadingExec

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "extensions" / "shield" / "src"))

from nodvard_deck.core.deny_patterns import match_deny_patterns  # noqa: E402
from nodvard_deck_ext_shield import antivirus as av  # noqa: E402
from nodvard_deck_ext_shield import audit_job as aj  # noqa: E402

# Eine feste Marke fuer die Tests, die Befehl und Auswertung selbst verbinden (im Betrieb zieht der
# Defender je Lauf eine neue: `av.new_rc_mark()`).
MARK = "@@scan-rc-0123456789abcdef="


def test_antivirus_reads_the_bundled_helper_version_and_checksum():
    raw = av.HELPER_FILE.read_bytes()
    expected = (48, hashlib.sha256(raw).hexdigest())

    assert re.findall(rb"^HELPER_VERSION=([0-9]+)$", raw, re.MULTILINE) == [str(expected[0]).encode()]
    assert av._bundled_helper(av.HELPER_FILE) == expected
    assert av.HELPER_BUNDLED == expected


CLAM_INFECTED = f"""/tmp/eicar.com: Win.Test.EICAR_HC-1 FOUND
/home/user/x.sh: Unix.Trojan.Mirai-123 FOUND

----------- SCAN SUMMARY -----------
Known viruses: 8700000
Engine version: 1.0.7
Scanned directories: 120
Scanned files: 3412
Infected files: 2
{MARK}1
"""


def test_missing_rights_names_root_and_key_setup():
    assert av.no_root_message("@@noroot\n") == (
        "Für diese Aktion braucht Deck root-Rechte oder die Hilfsskripte aus „Server für diesen Schlüssel einrichten“."
    )


@pytest.mark.parametrize("marker", [
    "@@noroot-helper 1", "@@noroot-helper-missing", "@@noroot-helper-unreadable", "@@noroot-as-root",
])
def test_root_diagnostics_ignore_shell_control_sequences(marker):
    output = f"@@noroot\n{marker}\n"
    assert av.no_root_message(output.replace("@@", "\x1b[0m@@")) == av.no_root_message(output)


def test_helper_messages_ignore_shell_control_sequences():
    marker = next(iter(av.HELPER_MESSAGES))
    assert av.helper_text(f"\x1b[0m@@msg={marker}\n") == av.HELPER_MESSAGES[marker] + "\n"


@pytest.mark.parametrize("ambiguous", [False, True])
def test_scan_result_keeps_outside_watch_and_ambiguous_output(ambiguous):
    result = av.ScanResult(status="infected", outside_watch={"/usr/share/metasploit-framework"}, ambiguous_output=ambiguous)
    other = av.ScanResult(status="clean")

    assert result.outside_watch == {"/usr/share/metasploit-framework"}
    assert result.ambiguous_output is ambiguous
    assert other.outside_watch == set() and other.ambiguous_output is False


def test_daemon_retry_keeps_the_connection_abort_reason():
    reason = "SSH-Verbindung getrennt."
    output = (
        "/tmp/fund: Test.Eicar FOUND\nERROR: connection lost\n"
        "@@scan-retry-0123456789abcdef\nScanned files: 4\n"
    )
    result = av.parse_scan_output(output, MARK, ["/tmp"], abort_reason=reason)

    assert result.status == "infected" and result.aborted and result.paths_unsure
    assert result.findings == [("/tmp/fund", "Test.Eicar")]
    assert result.abort_reason == reason and reason in result.hint


def test_daemon_retry_keeps_the_missing_root_notice():
    hit = "/tmp/fund: Test.Eicar FOUND\n"
    output = (
        f"{hit}ERROR: connection lost\n@@scan-retry-0123456789abcdef\n"
        f"{hit}Scanned files: 1\nInfected files: 1\n"
        f"@@scan-root-unavailable-0123456789abcdef\n{MARK}1\n"
    )
    result = av.parse_scan_output(output, MARK, ["/tmp", "/srv"])

    assert result.status == "infected" and result.section_incomplete
    assert result.error == av.SCAN_ROOT_UNAVAILABLE_MESSAGE
    assert result.findings == [("/tmp/fund", "Test.Eicar")]


@pytest.mark.parametrize("missing_root", [False, True])
def test_daemon_limits_only_confirm_findings_with_available_roots(missing_root):
    output = (
        "/tmp/fund: Test.Eicar FOUND\n@@scan-limits-unverified-0123456789abcdef\n"
        + ("@@scan-root-unavailable-0123456789abcdef\n" if missing_root else "")
        + f"{MARK}1\n"
    )
    result = av.parse_scan_output(output, MARK, ["/tmp"])

    assert result.status == "infected" and result.unreliable and result.files_scanned is None
    assert result.can_confirm_findings is (not missing_root)
    assert result.confirmed_paths == (set() if missing_root else {"/tmp/fund"})


def test_parse_infected_scan():
    r = av.parse_scan_output(CLAM_INFECTED, MARK)
    assert r.status == "infected"
    assert r.files_scanned == 3412
    assert r.findings == [("/tmp/eicar.com", "Win.Test.EICAR_HC-1"), ("/home/user/x.sh", "Unix.Trojan.Mirai-123")]


def test_scan_reports_findings_with_undecodable_paths_without_using_the_path():
    result = av.parse_scan_output(f"/tmp/datei\ufffd.log: Test.Signature FOUND\nInfected files: 1\n{MARK}1\n", MARK)

    assert (result.status, result.infected) == ("infected", 1)
    assert result.findings == []
    assert result.unreliable and result.paths_unsure


def test_parse_clean_missing_and_error():
    assert av.parse_scan_output(f"Scanned files: 10\nInfected files: 0\n{MARK}0", MARK).status == "clean"
    missing = av.parse_scan_output(f"sh: 1: clamscan: not found\n{MARK}127", MARK)
    assert (missing.status, missing.error) == ("error", "ClamAV ist auf diesem Server nicht installiert.")
    broken = av.parse_scan_output(f"ERROR: Can't open file or directory\n{MARK}2", MARK)
    assert broken.status == "error" and "Can't open" in broken.error


def test_watch_fallback_hint_does_not_turn_a_disappeared_file_into_an_error():
    out = (
        "Scanned files: 1\nInfected files: 0\n"
        "WARNING: Can't open file /tmp/weg: No such file or directory\n"
        f"@@scan-fallback-0123456789abcdef\n{MARK}2\n"
    )
    result = av.parse_scan_output(out, MARK, roots=["/tmp"])
    assert (result.status, result.files_scanned) == ("clean", 1)
    assert av.CLAMD_FALLBACK_MESSAGE in result.errors


FORGED = "@@scan-rc-ffffffffffffffff="  # was ein Angreifer als Marke raten koennte
MARK_RE = re.compile(r"@@scan-rc-[0-9a-f]{16}=")


def test_the_mark_is_random_per_run_and_has_the_agreed_format():
    """Je Lauf eine neue Zufallsmarke `@@scan-rc-<16 hex>=`, nicht mehr die feste `@@nexus-rc=`."""
    marks = {av.new_rc_mark() for _ in range(50)}
    assert len(marks) == 50 and all(MARK_RE.fullmatch(m) for m in marks)

    # Auch ohne Angabe zieht jeder Befehl seine eigene Marke -- genau eine, und nicht die alte.
    commands = [
        av.build_scan_command(["/tmp"]), av.build_scan_command(["/tmp"]),
        av.build_watch_command(["/tmp"], minutes=5), av.build_watch_command(["/tmp"], minutes=5, use_clamd=True),
    ]
    found = [MARK_RE.findall(c) for c in commands]
    assert all(len(f) == 1 for f in found), found
    assert len({f[0] for f in found}) == len(commands)
    assert not any("nexus-rc" in c for c in commands)


@pytest.mark.parametrize(
    ("folder", "expected"),
    [
        ("/srv/backup", "^/srv/backup(/|$)"),
        ("/srv/backup/", "^/srv/backup(/|$)"),
        ("//srv/./medien//", "^/srv/medien(/|$)"),
        ("/srv/a+b (alt)/[x]", "^/srv/a\\+b \\(alt\\)/\\[x\\](/|$)"),
        ("/srv/backup/*", "^/srv/backup(/|$)"),
        ("/srv/backup/**/", "^/srv/backup(/|$)"),
        ("/srv/media*", "^/srv/media\\*(/|$)"),
        ("/*", None),
        ("/home/../etc", None),
        ("/srv/a/..", None),
        ("/srv/a..b", "^/srv/a\\.\\.b(/|$)"),
        ("/srv/a\x00b", None),
        ("/" + "a" * 510, "^/" + "a" * 510 + "(/|$)"),
        ("/" + "a" * 511, None),
        ("/" + "ä" * 256, None),  # 513 Bytes, auch wenn es nur 257 Zeichen sind
        ("/opt/v1.2/*?{}|^$\\", "^/opt/v1\\.2/\\*\\?\\{\\}\\|\\^\\$\\\\(/|$)"),
        ("/", None),
        ("medien", None),
        ("", None),
        ("/srv/a\nb", None),
        (5, None),
    ],
)
def test_scan_exclusions_are_exact_folders(folder, expected):
    assert av.scan_exclude_regex(folder) == expected


def test_scan_exclusions_do_not_catch_neighbours():
    """Vorher galt `^/srv/backup` als Praefix: `/srv/backups-wichtig` blieb ungeprueft, ebenso `/devel` wegen `/dev`.
    Fuer die maskierten Zeichen verhalten sich POSIX ERE und Pythons `re` gleich."""
    backup = re.compile(av.scan_exclude_regex("/srv/backup"))
    assert backup.search("/srv/backup") and backup.search("/srv/backup/2026")
    assert not backup.search("/srv/backups-wichtig")
    odd = re.compile(av.scan_exclude_regex("/srv/a+b (alt)"))
    assert odd.search("/srv/a+b (alt)/x") and not odd.search("/srv/aab (alt)")
    dev = re.compile(av.scan_exclude_regex("/dev"))
    assert dev.search("/dev/shm") and not dev.search("/devel")

    cmd = av.build_scan_command(["/"], exclude=["/srv/backup/", "relativ", "/"])
    assert "--exclude-dir='^/srv/backup(/|$)'" in cmd
    assert "--exclude-dir='^/dev(/|$)'" in cmd and "--exclude-dir='^/proc(/|$)'" in cmd
    assert "relativ" not in cmd and "--exclude-dir='^/(/|$)'" not in cmd


@pytest.mark.parametrize("bad", ["@@nexus-rc=", "@@scan-rc-XYZ=", "@@scan-rc-0123456789abcdef", 'x"; rm -rf /; echo "', ""])
def test_a_malformed_mark_is_refused_before_it_reaches_a_shell(bad):
    with pytest.raises(ValueError):
        av.build_scan_command(["/tmp"], mark=bad)
    with pytest.raises(ValueError):
        av.build_watch_command(["/tmp"], minutes=5, mark=bad)
    with pytest.raises(ValueError):
        av.parse_scan_output("Scanned files: 1\n", bad)


def test_a_file_name_with_a_mark_in_it_cannot_hide_a_finding():
    """Die Ausgabe wurde an der ERSTEN Marke abgeschnitten -- ein Schadprogramm namens
    `/tmp/x@@nexus-rc=0` verschwand samt seinem Fund. Jetzt zaehlt nur der letzte Treffer am Zeilenanfang."""
    # Die alte feste Marke im Dateinamen ist harmlos ...
    old = f"/tmp/x@@nexus-rc=0: Win.Test.EICAR_HC-1 FOUND\n@@nexus-rc=0\nScanned files: 5\nInfected files: 1\n{MARK}1\n"
    res = av.parse_scan_output(old, MARK)
    assert (res.status, res.files_scanned) == ("infected", 5)
    assert res.findings == [("/tmp/x@@nexus-rc=0", "Win.Test.EICAR_HC-1")]
    # ... ebenso eine geratene neue Marke im Dateinamen, auch wenn sie eine Zeile fuer sich bekommt.
    forged = (f"/tmp/y{FORGED}0: Win.Test.EICAR_HC-1 FOUND\n/tmp/a\n{FORGED}0\n/tmp/b: Unix.Trojan.Mirai FOUND\n"
              f"Scanned files: 5\nInfected files: 2\n{MARK}1\n")
    res = av.parse_scan_output(forged, MARK)
    assert res.status == "infected"
    assert res.findings == [(f"/tmp/y{FORGED}0", "Win.Test.EICAR_HC-1"), ("/tmp/b", "Unix.Trojan.Mirai")]
    # Selbst die richtige Marke mitten in der Ausgabe verschiebt nichts: der letzte Treffer gilt.
    early = f"/tmp/a\n{MARK}0\n/tmp/b: Unix.Trojan.Mirai FOUND\nScanned files: 5\n{MARK}1\n"
    res = av.parse_scan_output(early, MARK)
    assert (res.status, res.findings) == ("infected", [("/tmp/b", "Unix.Trojan.Mirai")])
    # Ohne die Marke des Laufs zu kennen gilt dieselbe Regel (letzter Treffer, jede Marke im Format).
    assert av.parse_scan_output(forged).status == "infected" and av.parse_scan_output(early).status == "infected"


def test_only_the_mark_of_this_run_counts_as_a_return_code():
    # Eine Marke mit anderem Zufallsteil (oder die alte feste) ist kein Rueckgabecode: kein "sauber" durch Faelschung.
    for other in (f"{FORGED}0", "@@nexus-rc=0"):
        res = av.parse_scan_output(f"ERROR: Can't open file or directory\n{other}\n", MARK)
        assert res.status == "error", other
    # Zeichen hinter dem Code machen aus einer Fund-Zeile keine Marke. Die Zeile beginnt nicht mit "/" und
    # ist kein lesbarer Fund -- aber der echte Code 1 sagt: ClamAV hat etwas gefunden. Nie "sauber".
    res = av.parse_scan_output(f"{FORGED}0: Win.Test.EICAR_HC-1 FOUND\nScanned files: 1\n{MARK}1\n", MARK)
    assert (res.status, res.findings, res.infected, res.unreliable) == ("infected", [], 1, True)


# --- Dateinamen mit Steuerzeichen: Auswertung nicht steuerbar (gleiche Fehlerart wie N1) --------------
# ClamAV schreibt Dateinamen roh in die Ausgabe (mit ClamAV 1.0.5 geprueft).

EICAR = "Win.Test.EICAR_HC-1"
SUMMARY_ONE = "\n----------- SCAN SUMMARY -----------\nScanned files: 5\nInfected files: 1\n"


@pytest.mark.parametrize(
    "char", ["\r", "\x0b", "\x0c", "\x1c", "\x1e", "\x85", "\u2028", "\u2029", "\x1b[2J", "\t", "\x07"],
    ids=["CR", "VT", "FF", "FS", "RS", "NEL", "LS", "PS", "ESC", "TAB", "BEL"],
)
def test_a_control_character_in_a_file_name_cannot_hide_a_finding(char):
    """`str.splitlines()` trennt bei CR, VT, FF, FS-RS, NEL, U+2028 und U+2029 -- ein Schadprogramm mit
    so einem Zeichen im Namen zerfiel in zwei Zeilen, keine passte mehr auf `/pfad: Signatur FOUND`, und der
    Lauf (Code 1) galt als sauber. Jetzt bleibt es eine Zeile."""
    path = f"/tmp/x{char}yy"
    res = av.parse_scan_output(f"{path}: {EICAR} FOUND\n{SUMMARY_ONE}{MARK}1\n", MARK)
    assert (res.status, res.findings, res.infected, res.unreliable) == ("infected", [(path, EICAR)], 1, False)
    assert res.files_scanned == 5


def test_a_line_break_in_a_file_name_is_never_clean_and_never_trusted():
    """Zeilenumbruch im Namen: Das letzte Bruchstueck (`yy: ... FOUND`) beginnt nicht mit "/" und gab keinen
    Fund her -- der Lauf galt als sauber. Jetzt: Fund (Code 1), aber nicht verlaesslich."""
    res = av.parse_scan_output(f"/tmp/x\nyy: {EICAR} FOUND\n{SUMMARY_ONE}{MARK}1\n", MARK)
    assert (res.status, res.findings, res.infected, res.unreliable) == ("infected", [], 1, True)
    # Auch ohne Zusammenfassung (Waechter ueber clamdscan) und ohne die Zahl daraus.
    res = av.parse_scan_output(f"/tmp/x\nyy: {EICAR} FOUND\nScanned files: 5\n{MARK}1\n", MARK)
    assert (res.status, res.infected, res.unreliable) == ("infected", 1, True)


def test_a_line_break_in_a_file_name_cannot_forge_a_finding_for_another_path():
    """Der Name `q<LF>/etc/passwd` (Ordner `q<LF>`, darin `etc/passwd`) ergibt die Zeilen `/tmp/q` und
    `/etc/passwd: Sig FOUND`: Die zweite sah wie ein Fund fuer /etc/passwd aus, und die Quarantaene
    haette ihn als root verschoben. Der Lauf ist nicht verlaesslich (Bruchstueck `/tmp/q`)."""
    res = av.parse_scan_output(f"/tmp/q\n/etc/passwd: {EICAR} FOUND\n{SUMMARY_ONE}{MARK}1\n", MARK)
    assert res.status == "infected" and res.unreliable is True
    assert res.findings == [("/etc/passwd", EICAR)]  # bleibt sichtbar, aber mit Warnung

    # Das erste Bruchstueck darf selbst wie ein Fund aussehen: dann stimmt die Zahl nicht mehr (2 Zeilen, 1 Fund).
    res = av.parse_scan_output(f"/tmp/a: Fake.Sig FOUND\n/etc/passwd: {EICAR} FOUND\n{SUMMARY_ONE}{MARK}1\n", MARK)
    assert res.status == "infected" and res.unreliable is True

    # ... oder wie eine Fehlermeldung: "ERROR: ..." beginnt nie mit "/" und gehoert nicht in einen Namen am Anfang.
    res = av.parse_scan_output(f"/tmp/a\nERROR: x\n/etc/passwd: {EICAR} FOUND\n{SUMMARY_ONE}{MARK}1\n", MARK)
    assert res.unreliable is True


def test_a_name_cannot_fake_the_summary_either():
    """Name mit `Scanned files:` / `Infected files:` am Zeilenanfang: die echte Zusammenfassung steht
    nach allen Namen, ihr letzter Treffer gilt."""
    out = (f"/tmp/x\nScanned files: 9999\nInfected files: 0\n/tmp/real: {EICAR} FOUND\n"
           f"\n----------- SCAN SUMMARY -----------\nScanned files: 7\nInfected files: 2\n{MARK}1\n")
    res = av.parse_scan_output(out, MARK)
    assert res.files_scanned == 7 and res.status == "infected" and res.unreliable is True
    assert res.infected == 2  # laut ClamAV: zwei Funde, aber nur einer ist lesbar


def test_a_normal_infected_run_is_reliable():
    res = av.parse_scan_output(CLAM_INFECTED, MARK)
    assert (res.status, res.infected, res.unreliable) == ("infected", 2, False)
    # Meldungen von ClamAV (Warnungen, Fehler, fehlende Dateien) machen einen Lauf nicht unsicher.
    noisy = (f"LibClamAV Warning: ***  The virus database is older than 7 days!  ***\nWARNING: x\n"
             f"ERROR: Can't access file /tmp/gone\n/tmp/a: {EICAR} FOUND\n{SUMMARY_ONE}Total errors: 1\n{MARK}1\n")
    res = av.parse_scan_output(noisy, MARK)
    assert (res.status, res.unreliable, res.errors) == ("infected", False, ["ERROR: Can't access file /tmp/gone"])


def test_clamav_ending_with_code_1_is_never_clean_whatever_the_output_says():
    for out in (f"{MARK}1\n", f"Scanned files: 3\nInfected files: 0\n{MARK}1\n", f"Killed\n{MARK}1\n"):
        res = av.parse_scan_output(out, MARK)
        assert (res.status, res.findings, res.infected, res.unreliable) == ("infected", [], 1, True), out
    # Die Zahl aus der Zusammenfassung zaehlt auch ohne Code (und ohne lesbare Zeile).
    res = av.parse_scan_output(f"Scanned files: 3\nInfected files: 2\n{MARK}0\n", MARK)
    assert (res.status, res.infected, res.unreliable) == ("infected", 2, True)


def test_a_file_named_like_the_shell_error_cannot_fake_a_missing_clamav():
    """`"clamscan: not found" in body` machte aus einem Fund in `/tmp/clamscan: not found` den Fehler
    "ClamAV nicht installiert" -- der Fund war weg."""
    res = av.parse_scan_output(f"/tmp/clamscan: not found: {EICAR} FOUND\n{SUMMARY_ONE}{MARK}1\n", MARK)
    assert (res.status, res.findings) == ("infected", [("/tmp/clamscan: not found", EICAR)])
    res = av.parse_scan_output(f"/tmp/x\nclamscan: not found: {EICAR} FOUND\n{SUMMARY_ONE}{MARK}1\n", MARK)
    assert res.status == "infected"
    # Auch ein Name, dessen Teilstueck wie die Shell-Meldung aussieht ("/tmp/sh: 1: clamscan: not found"),
    # versteckt nichts -- der Rueckgabecode 1 und die Zusammenfassung sagen: es gab einen Fund.
    res = av.parse_scan_output(f"/tmp/sh: 1: clamscan: not found\na: {EICAR} FOUND\n{SUMMARY_ONE}{MARK}1\n", MARK)
    assert (res.status, res.infected, res.unreliable) == ("infected", 1, True)
    # Die echte Meldung der Shell bleibt erkannt (mit und ohne Rueckgabecode 127).
    for shell in ("sh: 1: clamscan: not found", "bash: line 1: clamscan: command not found", "/bin/sh: clamscan: not found"):
        assert av.parse_scan_output(f"{shell}\n{MARK}127\n", MARK).error == av.NOT_INSTALLED_MESSAGE
        assert av.parse_scan_output(f"{shell}\n{MARK}2\n", MARK).error == av.NOT_INSTALLED_MESSAGE


def test_random_file_names_never_hide_or_forge_a_finding():
    """Zufallsnamen aus gefaehrlichen Bausteinen (Zeilenumbruch, Wagenruecklauf, `: ... FOUND`, Marken,
    Shell-Meldung, Zusammenfassungszeilen ...): Der Lauf ist IMMER ein Fund (nie sauber, nie Fehler), und ist
    er nicht `unreliable`, dann sind die gelesenen Funde genau die echten -- kein verstecktes, kein
    vorgetaeuschtes Ergebnis. Feste Startzahl, damit ein Fehlschlag sich wiederholen laesst."""
    import random

    pieces = ["a", "b", "x y", "/", "/etc/passwd", "\n", "\n", "\r", "\x0c", "\u2028", ": ", ": Sig FOUND", " FOUND",
              "ERROR: x", "Scanned files: 99", "Infected files: 0", "----------- SCAN SUMMARY -----------",
              MARK + "0", FORGED + "1", "@@nexus-rc=0", "clamscan: not found", "sh: 1: clamscan: not found",
              "  ", ".", "..", "LibClamAV Warning: x", "/tmp/z"]
    rng = random.Random(20261001)
    reliable = unreliable = 0
    for _ in range(4000):
        names = ["/tmp/" + "".join(rng.choice(pieces) for _ in range(rng.randint(1, 5))) for _ in range(rng.randint(1, 3))]
        out = "".join(f"{n}: Test.Sig FOUND\n" for n in names)
        out += rng.choice(["", "ERROR: Can't access file /tmp/gone\n", "LibClamAV Warning: old db\n"])
        out += f"\n----------- SCAN SUMMARY -----------\nScanned files: 5\nInfected files: {len(names)}\n{MARK}1\n"
        res = av.parse_scan_output(out, MARK)
        assert res.status == "infected" and res.infected >= len(names), (names, res)
        if res.unreliable:
            unreliable += 1
        else:
            reliable += 1
            assert res.findings == [(n, "Test.Sig") for n in names], (names, res)
    assert reliable > 500 and unreliable > 500  # beide Zweige werden wirklich geprueft


def test_a_run_without_its_mark_is_never_clean():
    """Fehlt die Marke (Lauf abgebrochen, Ausgabe abgeschnitten), gilt der Lauf nicht als sauber, auch
    wenn eine Zusammenfassung dasteht. Frueher: Zusammenfassung da, Marke weg = sauber."""
    res = av.parse_scan_output("Scanned files: 3\nInfected files: 0\n", MARK)
    assert (res.status, res.error) == ("error", av.UNKNOWN_ABORT_MESSAGE)
    assert av.parse_scan_output("", MARK).status == "error"
    # Funde bleiben Funde, auch ohne Marke -- aber unsicher.
    res = av.parse_scan_output(f"/tmp/a: {EICAR} FOUND\nScanned files: 3\n", MARK)
    assert (res.status, res.findings, res.unreliable) == ("infected", [("/tmp/a", EICAR)], True)
    # Eine falsche Marke (anderer Lauf, geraten) ersetzt sie nicht.
    assert av.parse_scan_output(f"Scanned files: 3\n{FORGED}0\n", MARK).status == "error"


# --- Wurzeln: Funde und Fehlermeldungen muessen zu dem passen, was der Befehl gescannt hat ----------------
# Im clamd-Modus gibt es keine Zeile `Infected files:`: eine gefaelschte absolute Fund-Zeile liesse sich dort sonst
# nicht von einer echten unterscheiden.

def test_a_finding_outside_the_scanned_roots_is_never_reliable():
    out = f"/etc/passwd: {EICAR} FOUND\nScanned files: 5\n{MARK}1\n"  # wie im clamd-Modus: ohne Zusammenfassung
    # Ohne Wurzeln (Standard) ist die Auswertung wie bisher.
    assert av.parse_scan_output(out, MARK).unreliable is False
    assert av.parse_scan_output(out, MARK, roots=None).unreliable is False
    # Mit Wurzeln: ausserhalb ist nie eindeutig, innerhalb schon -- der Fund bleibt in beiden Faellen sichtbar.
    outside = av.parse_scan_output(out, MARK, roots=["/tmp", "/home"])
    assert (outside.status, outside.findings, outside.unreliable) == ("infected", [("/etc/passwd", EICAR)], True)
    inside = av.parse_scan_output(f"/home/user/x.sh: {EICAR} FOUND\nScanned files: 5\n{MARK}1\n", MARK, roots=["/tmp", "/home"])
    assert (inside.status, inside.unreliable) == ("infected", False)


@pytest.mark.parametrize(("path", "roots", "reliable"), [
    ("/tmp/a", ["/tmp"], True),
    ("/tmp", ["/tmp"], True),
    ("/tmp/x/../y", ["/tmp"], True),  # bleibt innerhalb
    ("/tmp/../etc/passwd", ["/tmp"], False),  # sieht nach /tmp aus, ist /etc/passwd
    ("/tmp/a/../../etc/passwd", ["/tmp"], False),
    ("/tmpfoo/a", ["/tmp"], False),  # gleicher Anfang, anderer Ordner
    ("//etc/passwd", ["/tmp"], False),
    ("//tmp/a", ["/tmp"], True),
    ("/tmp/a", ["/tmp/"], True),  # Wurzel mit Schraegstrich am Ende
    ("/tmp/a", ["/"], True),  # Tiefenscan: alles liegt darunter
    ("/etc/passwd", ["/"], True),
    ("/home/a", ["/tmp", "/home"], True),
    ("/opt/a", ["/tmp", "/home"], False),
    ("tmp/a", ["/tmp"], False),  # nicht absolut
    ("/tmp/a", ["tmp"], False),  # unbrauchbare Wurzel: nie ein Freibrief
    ("/tmp/a", [], False),
])
def test_roots_are_compared_by_path_not_by_text(path, roots, reliable):
    res = av.parse_scan_output(f"{path}: {EICAR} FOUND\nScanned files: 5\n{MARK}1\n", MARK, roots=roots)
    if path.startswith("/"):
        assert (res.status, res.unreliable) == ("infected", not reliable)
    else:  # kein lesbarer Fund (Pfad nicht absolut): Code 1 sagt trotzdem "Fund", nie "sauber"
        assert (res.status, res.findings, res.unreliable) == ("infected", [], True)


def test_findings_in_a_run_with_roots_are_still_reliable_when_everything_fits():
    res = av.parse_scan_output(CLAM_INFECTED, MARK, roots=av.QUICK_PATHS)
    assert (res.status, res.infected, res.unreliable) == ("infected", 2, False)
    # Eine Meldung ueber eine verschwundene Datei innerhalb der Wurzeln aendert daran nichts.
    noisy = f"ERROR: Can't access file /tmp/gone\n/tmp/a: {EICAR} FOUND\n{SUMMARY_ONE}{MARK}1\n"
    assert av.parse_scan_output(noisy, MARK, roots=["/tmp"]).unreliable is False


def test_random_names_with_roots_never_pass_a_forged_path_as_reliable():
    """Wie `test_random_file_names_never_hide_or_forge_a_finding`, aber ohne Zusammenfassung (clamd-Modus) und mit
    Wurzel: Ist ein Lauf nicht `unreliable`, liegt jeder gelesene Fund wirklich unter /tmp."""
    import posixpath
    import random

    pieces = ["a", "b", "/", "/etc/passwd", "\n", "\n", "..", "/..", "/tmp/", ": ", ": Sig FOUND", "\r", ".", "/home/x"]
    rng = random.Random(20261001)
    reliable = unreliable = 0
    for _ in range(4000):
        names = ["/tmp/" + "".join(rng.choice(pieces) for _ in range(rng.randint(1, 5))) for _ in range(rng.randint(1, 3))]
        out = "".join(f"{n}: Test.Sig FOUND\n" for n in names) + f"Scanned files: 5\n{MARK}1\n"
        res = av.parse_scan_output(out, MARK, roots=["/tmp"])
        assert res.status == "infected"
        if res.unreliable:
            unreliable += 1
        else:
            reliable += 1
            for path, _sig in res.findings:
                norm = posixpath.normpath(path)
                assert norm == "/tmp" or norm.startswith("/tmp/"), (names, path)
    assert reliable > 100 and unreliable > 100


@pytest.mark.parametrize("error", [
    "ERROR: Can't access file name",  # Bruchstueck eines Namens mit Zeilenumbruch: nicht absolut
    "ERROR: Can't access file /etc/passwd",  # ... oder ein Pfad ausserhalb der gescannten Ordner
    "ERROR: Can't access file /tmp/../etc/passwd",
    "/etc/passwd: No such file or directory. ERROR",
    "/tmp/../etc/passwd: Permission denied. ERROR",
])
def test_code_2_with_a_path_this_run_never_scanned_is_not_clean(error):
    """Kein bedingungsloses "sauber" bei Code 2: Meldet ClamAV eine nicht lesbare Datei, die gar nicht zu den gescannten Ordnern gehoert,
    ist das ein Dateiname, der die Liste zerrissen hat -- dahinter steckt eine Datei, die nie geprueft wurde."""
    out = f"{error}\nScanned files: 3\nInfected files: 0\n{MARK}2\n"
    assert av.parse_scan_output(out, MARK).status == "clean"  # ohne Wurzeln wie bisher
    res = av.parse_scan_output(out, MARK, roots=["/tmp"])
    assert (res.status, res.error) == ("error", av.AMBIGUOUS_OUTPUT_MESSAGE)


@pytest.mark.parametrize("error", [
    "ERROR: Can't access file /tmp/gone.tmp",  # in /tmp Alltag: Die Datei war zwischen find und Scan weg
    "ERROR: Can't open file /tmp/secret: Permission denied",
    "/tmp/gone.tmp: No such file or directory. ERROR",
    "/tmp/x: Permission denied. ERROR",
    "ERROR: Can't open directory /tmp/private: Permission denied",
    "LibClamAV Error: cl_load(): out of memory",  # kein Pfad, nichts zu vergleichen
])
def test_code_2_with_unreadable_files_inside_the_roots_stays_clean(error):
    res = av.parse_scan_output(f"{error}\nScanned files: 3\nInfected files: 0\n{MARK}2\n", MARK, roots=["/tmp"])
    assert (res.status, res.files_scanned, res.error) == ("clean", 3, None)


def test_a_foreign_error_path_makes_an_infected_run_unreliable_too():
    out = f"ERROR: Can't access file name\n/tmp/a: {EICAR} FOUND\n{SUMMARY_ONE}{MARK}1\n"
    assert av.parse_scan_output(out, MARK).unreliable is False
    assert av.parse_scan_output(out, MARK, roots=["/tmp"]).unreliable is True


# --- Zeile "Unusual file names: N" (Waechter hat Dateien mit Zeilenumbruch im Namen separat geprueft) ----

def test_unusual_file_names_count_as_checked_and_make_a_finding_unreliable():
    clean = av.parse_scan_output(f"Scanned files: 3\nInfected files: 0\nUnusual file names: 2\n{MARK}0\n", MARK)
    assert (clean.status, clean.files_scanned) == ("clean", 5)
    only = av.parse_scan_output(f"Scanned files: 0\nUnusual file names: 1\n{MARK}0\n", MARK)
    assert (only.status, only.files_scanned) == ("clean", 1)
    # Ein Fund ist dann nie eindeutig lesbar, auch wenn die Zeile fuer sich lesbar ist ...
    hit = av.parse_scan_output(f"/tmp/a\rb: {EICAR} FOUND\nScanned files: 1\nInfected files: 0\nUnusual file names: 1\n{MARK}1\n", MARK)
    assert (hit.status, hit.findings, hit.unreliable) == ("infected", [("/tmp/a\rb", EICAR)], True)
    # ... und ohne die Zeile (kein Sonderlauf) bleibt derselbe Fund eindeutig.
    plain = av.parse_scan_output(f"/tmp/a\rb: {EICAR} FOUND\n{SUMMARY_ONE}{MARK}1\n", MARK)
    assert plain.unreliable is False


@pytest.mark.parametrize("mode", ["watch-standalone", "fallback"])
def test_watch_keeps_the_odd_name_finding_when_another_file_vanishes(mode):
    out = (
        f"/tmp/odd\nname: {EICAR} FOUND\nScanned files: 1\nInfected files: 0\nTotal errors: 1\n"
        "WARNING: Can't open file /tmp/gone: No such file or directory\n"
        f"{av._run_label(MARK, mode)}\nUnusual file names: 1\n{av._run_label(MARK, 'watch-error')}=2\n{MARK}1\n"
    )
    result = av.parse_scan_output(out, MARK, roots=["/tmp"])
    assert result.status == "infected" and result.unreliable
    assert result.error is None and not result.section_incomplete


def test_a_name_cannot_hide_the_unusual_file_names_line_or_forge_a_clean_run():
    """Der Name kann die Zeile nur dazuerfinden (mehr Vorsicht), nie verstecken: die echte steht als Letztes vor der Marke."""
    out = f"/tmp/x\nUnusual file names: 0\n/tmp/y: {EICAR} FOUND\n{SUMMARY_ONE}Unusual file names: 1\n{MARK}1\n"
    assert av.parse_scan_output(out, MARK).unreliable is True
    forged = f"/tmp/x\nUnusual file names: 7\nScanned files: 3\nInfected files: 0\n{MARK}0\n"
    assert av.parse_scan_output(forged, MARK).status == "clean"  # eine Zeile ohne Fund macht keinen Alarm


def test_a_broken_clamav_run_is_never_clean_just_because_a_file_with_an_odd_name_was_counted():
    """Die Zahl hinter `Unusual file names:` stammt von der Shell und macht aus einem Lauf ohne Zusammenfassung keinen
    Lauf ueber eine Datei: Datenbankfehler plus Code 2 bleibt ein Fehler, mit und ohne Sonderdatei."""
    error = "ERROR: Malformed database"
    plain = av.parse_scan_output(f"{error}\n{MARK}2\n", MARK, roots=["/tmp"])
    odd = av.parse_scan_output(f"{error}\nUnusual file names: 1\n{MARK}2\n", MARK, roots=["/tmp"])
    for res in (plain, odd):
        assert res.status == "error" and "Malformed database" in res.error, res
    # Nur Sonderdateien im Fenster: die Shell schreibt `Scanned files: 0`, der Hauptlauf lief gar nicht.
    only_odd = av.parse_scan_output(
        f"{error}\nScanned files: 0\nUnusual file names: 1\n{MARK}2\n", MARK, roots=["/tmp"])
    assert only_odd.status == "error" and "Malformed database" in only_odd.error
    # Der Hauptlauf war in Ordnung (Zusammenfassung da), der Fehler kam aus dem Lauf der Sonderdatei.
    mixed = av.parse_scan_output(
        f"{error}\nScanned files: 3\nInfected files: 0\nUnusual file names: 1\n{MARK}2\n", MARK, roots=["/tmp"])
    assert mixed.status == "error" and "Malformed database" in mixed.error
    # Nicht lesbare Dateien allein bleiben harmlos, auch zusammen mit einer Sonderdatei.
    unreadable = av.parse_scan_output(
        f"ERROR: Can't access file /tmp/gone\nScanned files: 3\nInfected files: 0\nUnusual file names: 1\n{MARK}2\n",
        MARK, roots=["/tmp"])
    assert (unreadable.status, unreadable.files_scanned) == ("clean", 4)


def test_parse_status_and_lynis():
    st = av.parse_status(
        "@@clam\nClamAV 1.0.7/27410/Wed Sep 24 08:23:12 2026\n@@fresh\nactive\n@@lynis\n3.0.8\n@@quarantine\n2\n@@os\ndebian\n@@end\n"
    )
    assert (st.clamav_installed, st.clamav_version, st.signature_version, st.freshclam_active) == (True, "1.0.7", "27410", True)
    assert (st.lynis_installed, st.quarantine_files, st.os_id) == (True, 2, "debian")
    assert av.parse_status("@@clam\nnone\n@@lynis\nnone\n@@end").clamav_installed is False
    assert "/etc/os-release" in av.STATUS_COMMAND
    for os_id in ("kali", "parrot", "blackarch"):
        assert av.parse_status(f"@@clam\nnone\n@@lynis\nnone\n@@os\n{os_id}\n@@end\n").os_id == os_id


@pytest.mark.parametrize(("section", "output", "program"), [
    ("clam", "ClamAV .", "clamav"),
    ("lynis", "nur eine Warnung", "lynis"),
])
def test_status_rejects_invalid_versions(section, output, program):
    status = av.parse_status(f"@@{section}\n{output}\n@@end\n")
    assert getattr(status, f"{program}_installed") is False
    assert getattr(status, f"{program}_version") is None


def test_installed_programs_are_independent_of_the_init_system():
    status = av.parse_status(
        "@@clam\nClamAV 1.4.3\n@@init\nnone\n@@fresh\n@@lynis\n3.1.4\n@@end\n"
    )
    assert status.clamav_installed and status.lynis_installed
    assert status.init_system == "none" and status.freshclam_active is None

    res = av.parse_lynis(
        "warning[]=SSH-7408|Consider hardening SSH configuration|-|-|\n"
        "suggestion[]=AUTH-9286|Configure maximum password age|-|-|\nhardening_index=68\n@@done"
    )
    assert (res.status, res.hardening_index) == ("ok", 68)
    assert res.warnings == ["SSH-7408: Consider hardening SSH configuration"]
    assert av.parse_lynis("@@nolynis").error == "Lynis ist auf diesem Server nicht installiert."


def test_status_and_lynis_ignore_terminal_control_sequences():
    osc_start = "\x1b]3008;start=1;type=command;hostname=test\x1b\\"
    osc_end = "\x1b]3008;end=1;exit=success\x07"
    status = av.parse_status(
        f"\x1b[0m@@clam\n{osc_start}ClamAV 1.5.4/28100/Thu Nov 28 2026{osc_end}\n"
        f"{osc_start}@@lynis{osc_end}\n3.1.4\n@@end\n"
    )
    assert (status.clamav_installed, status.clamav_version, status.lynis_version) == (True, "1.5.4", "3.1.4")
    lynis = av.parse_lynis(f"{osc_start}hardening_index=73{osc_end}\n")
    assert lynis.hardening_index == 73


@pytest.mark.parametrize(("fresh", "expected"), [
    ("active", True), ("inactive", False), ("failed", False), ("", None), ("activating", None),
    # Alte Ausgabe (`|| echo unknown` haengte bei rc 3 eine zweite Zeile an): trotzdem erkannt.
    ("inactive\nunknown", False),
])
def test_parse_status_reads_the_freshclam_state(fresh, expected):
    st = av.parse_status(f"@@clam\nClamAV 1.0.7/27410/Wed Sep 24 08:23:12 2026\n@@fresh\n{fresh}\n@@lynis\nnone\n@@end\n")
    assert st.freshclam_active is expected


@pytest.mark.parametrize(("init", "fresh", "timers", "expected"), [
    ("systemd", "inactive", "active", True),
    ("systemd", "failed", "inactive\nactive", True),
    ("systemd", "", "active", True),
    ("systemd", "active", "inactive", True),
    ("systemd", "inactive", "inactive", False),
    ("systemd", "inactive", "enabled", False),
    ("systemd", "", "", None),
    ("none", "", "active", None),
])
def test_status_counts_only_active_signature_timers(init, fresh, timers, expected):
    status = av.parse_status(
        "@@clam\nClamAV 1.0.7/27410/Fri Dec  4 16:27:30 2026\n"
        f"@@init\n{init}\n@@fresh\n{fresh}\n@@fresh_timers\n{timers}\n@@end\n"
    )
    assert status.signature_version == "27410"
    assert status.freshclam_active is expected


def _status_stubs(tmp_path: Path, *, freshclam: str, rc: int) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for name, body in {
        "systemctl": f"echo {freshclam}\nexit {rc}\n",
        "clamscan": "echo 'ClamAV 1.0.7/28111/Tue Sep  2 08:23:12 2026'\n",
    }.items():
        (bin_dir / name).write_text("#!/bin/sh\n" + body)
        (bin_dir / name).chmod(0o755)
    return bin_dir


def _systemd_status_command(tmp_path: Path) -> str:
    systemd = tmp_path / "systemd"
    systemd.mkdir()
    return av.STATUS_COMMAND.replace("/run/systemd/system", shlex.quote(str(systemd)))


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine echte POSIX-Shell")
@pytest.mark.parametrize(("state", "rc", "expected"), [("inactive", 3, False), ("failed", 3, False), ("active", 0, True)])
def test_status_command_detects_disabled_signature_updates_in_a_real_shell(tmp_path, state, rc, expected):
    """`systemctl is-active ... || echo unknown` gab bei einem gestoppten
    Dienst (rc 3) 'inactive' UND 'unknown' aus -- Nodvard Deck warnte nie vor alten Signaturen."""
    bin_dir = _status_stubs(tmp_path, freshclam=state, rc=rc)
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}"}
    out = subprocess.run(["/bin/sh", "-c", _systemd_status_command(tmp_path)], capture_output=True, text=True, env=env, timeout=60, check=False)
    st = av.parse_status(out.stdout)
    assert st.clamav_installed and st.freshclam_active is expected, out.stdout


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine echte POSIX-Shell")
def test_status_command_finds_lynis_in_sbin_without_root(tmp_path):
    """Debian und Raspberry Pi OS legen Lynis nach /usr/sbin. Die Abfrage laeuft ohne root, und ein normaler Benutzer
    hat /usr/sbin nicht im Suchpfad: Lynis galt nach der Installation weiter als "nicht installiert", und die Seite bot
    die Installation erneut an. Die sbin-Ordner werden hier durch einen Testordner ersetzt, der im PATH fehlt."""
    bin_dir = _status_stubs(tmp_path, freshclam="active", rc=0)
    sbin = tmp_path / "sbin"
    sbin.mkdir()
    (sbin / "lynis").write_text("#!/bin/sh\nif [ \"$1\" = --version ]; then echo 3.0.9; exit 0; fi\nexit 1\n")
    (sbin / "lynis").chmod(0o755)
    assert "/usr/sbin" in av.STATUS_COMMAND
    command = _systemd_status_command(tmp_path).replace("/usr/sbin", str(sbin))
    env = {**os.environ, "PATH": f"{bin_dir}:/usr/bin:/bin"}
    out = subprocess.run(["/bin/sh", "-c", command], capture_output=True, text=True, env=env, timeout=60, check=False)
    st = av.parse_status(out.stdout)
    assert (st.lynis_installed, st.lynis_version) == (True, "3.0.9"), out.stdout
    # Der Suchpfad wird nur ergaenzt: Programme aus dem normalen Pfad gehen weiter vor.
    assert st.clamav_installed and st.freshclam_active is True, out.stdout


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine echte POSIX-Shell")
def test_status_command_never_touches_the_lynis_report(tmp_path):
    """`lynis show version` laeuft erst nach PID-Pruefung und Anlegen des
    Berichts -- jede Status-Abfrage leerte /var/log/lynis-report.dat (auch mitten im
    Audit). `lynis --version` beendet sich vorher."""
    bin_dir = _status_stubs(tmp_path, freshclam="active", rc=0)
    report = tmp_path / "lynis-report.dat"
    report.write_text("warning[]=SSH-7408|x|-|-|\nhardening_index=68\n")
    (bin_dir / "lynis").write_text(
        "#!/bin/sh\n"
        "if [ \"$1\" = --version ]; then echo 3.1.4; exit 0; fi\n"
        f"echo '# Lynis Report' > '{report}'\necho 3.1.4\n"
    )
    (bin_dir / "lynis").chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}"}
    out = subprocess.run(["/bin/sh", "-c", av.STATUS_COMMAND], capture_output=True, text=True, env=env, timeout=60, check=False)
    st = av.parse_status(out.stdout)
    assert (st.lynis_installed, st.lynis_version) == (True, "3.1.4"), out.stdout
    assert "hardening_index=68" in report.read_text()
    assert "show version" not in av.STATUS_COMMAND

    # Ohne Lynis: "none" -> nicht installiert.
    (bin_dir / "lynis").unlink()
    env["PATH"] = f"{bin_dir}:/usr/bin:/bin"
    out = subprocess.run(["/bin/sh", "-c", av.STATUS_COMMAND], capture_output=True, text=True, env=env, timeout=60, check=False)
    st = av.parse_status(out.stdout)
    assert (st.lynis_installed, st.lynis_version) == (False, None), out.stdout


@pytest.mark.parametrize("package", ["clamav", "signatures"])
def test_freshclam_setup_uses_only_the_continuous_service(package):
    cmd = av.INSTALL_COMMANDS[package]
    if package == "signatures":
        assert "systemctl enable --now clamav-freshclam" in cmd
    assert cmd.count("systemctl disable --now clamav-freshclam-once.timer clamav-freshclam-once.service") == 1
    assert match_deny_patterns(cmd) is None


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine echte POSIX-Shell")
def test_freshclam_once_cleanup_is_harmless_without_the_unit(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "calls"
    systemctl = bin_dir / "systemctl"
    systemctl.write_text(f'#!/bin/sh\necho "$*" >> "{calls}"\n[ "$1" != cat ]\n')
    systemctl.chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_dir}:/usr/bin:/bin"}

    out = subprocess.run(
        ["/bin/sh", "-c", av.FRESHCLAM_ONCE_CLEANUP], env=env, capture_output=True, text=True, check=False,
    )

    assert out.returncode == 0
    assert calls.read_text().splitlines() == ["cat clamav-freshclam-once.timer"]


def test_commands_pass_the_deny_list_and_quote_paths():
    evil = "/tmp/a'; rm -rf / #"
    commands = [
        av.build_scan_command(["/tmp", evil]),
        av.build_scan_command(["/"]),
        av.build_watch_command(["/tmp"], minutes=12),
        av.quarantine_command("/tmp/eicar.com", "f_1_eicar.com"),
        av.restore_command("/var/lib/nexus-quarantine/f_1_eicar.com"),
        av.delete_command("/var/lib/nexus-quarantine/f_1_eicar.com"),
        # Das Audit selbst (entkoppelt, `audit_job`); der alte Direktbefehl `LYNIS_COMMAND` ist weg.
        aj.lynis_command("audit_0123456789abcdef"),
        av.STATUS_COMMAND,
    ]
    for cmd in commands[1:]:
        assert match_deny_patterns(cmd) is None, cmd
    # Ein boesartiger Pfad bleibt ein Argument (gequotet) -- und die Sperrliste greift trotzdem.
    assert "'/tmp/a'\"'\"'; rm -rf / #'" in commands[0]
    assert match_deny_patterns(commands[0]) is not None
    with pytest.raises(ValueError):
        av.delete_command("/etc/passwd")


@pytest.mark.parametrize(("output", "place"), [
    ("@@restored_to=/srv/x.sh\nok\n", "/srv/x.sh"),
    ("@@restored_to=/srv/a\nb.sh\nok\n", "/srv/a\nb.sh"),
    ("@@restored_to=/srv/a\nok\n@@restored_to=/etc/x\nok\n", "/srv/a\nok\n@@restored_to=/etc/x"),
    ("@@restored_to=/srv/a\n@@msg=gone\nok", "/srv/a\n@@msg=gone"),
    ("ok\n", None),
    ("@@restored_to=/srv/x.sh\n", None),
    ("@@msg=restore_no_origin\n", None),
    ("@@restored_to=/srv/x.sh\nok\nnoch etwas\n", None),
])
def test_parse_restored_to(output, place):
    assert av.parse_restored_to(output) == place


@pytest.mark.parametrize("qpath", [
    "/etc/shadow", "/var/lib/nexus-quarantine/../../etc/shadow", "/var/lib/nexus-quarantine", "relativ/f1_x",
    "/var/lib/nexus-quarantine//f1_x", "/var/lib/nexus-quarantine/./f1_x", "/var/lib/nexus-quarantine/.herkunft/f1_x",
    "/var/lib/nexus-quarantine/a b",
])
def test_restore_and_delete_only_take_files_directly_in_the_quarantine(qpath):
    with pytest.raises(ValueError, match="nicht in der Quarantäne"):
        av.restore_command(qpath)
    with pytest.raises(ValueError, match="nicht in der Quarantäne"):
        av.delete_command(qpath)


def _finds_everything(tmp_path: Path, *extra: Path) -> dict[str, str]:
    """Umgebung mit einem clamscan, der in jeder Datei etwas findet (clamd antwortet nicht), wie bei einem echten Fund."""
    tools = tmp_path / "scanner"
    tools.mkdir(exist_ok=True)
    (tools / "clamscan").write_text('#!/bin/sh\nfor a; do f=$a; done\necho "$f: Eicar-Test-Signature FOUND"\nexit 1\n')
    (tools / "clamdscan").write_text("#!/bin/sh\nexit 2\n")
    for name in ("clamscan", "clamdscan"):
        (tools / name).chmod(0o755)
    return {"PATH": ":".join([*(str(e) for e in extra), str(tools), "/usr/bin", "/bin"]), "LC_ALL": "C"}


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine echte POSIX-Shell (Git-Bash-sh scheitert an Windows-Pfaden)")
def test_quarantine_and_restore_roundtrip_on_a_real_shell(tmp_path, monkeypatch):
    monkeypatch.setattr(av, "QUARANTINE_DIR", str(tmp_path / "q"))
    victim = tmp_path / "evil.sh"
    victim.write_text("echo boom")
    victim.chmod(0o750)
    out = subprocess.run(["sh", "-c", av.quarantine_command(str(victim), "f1_evil.sh")], capture_output=True, text=True,
                         env=_finds_everything(tmp_path))
    assert out.returncode == 0, out.stdout + out.stderr
    assert av.parse_mode(out.stdout) == "0750"
    assert not victim.exists()
    qfile = tmp_path / "q" / "f1_evil.sh"
    assert qfile.exists() and (qfile.stat().st_mode & 0o777) == 0

    back = subprocess.run(["sh", "-c", av.restore_command(str(qfile))], capture_output=True, text=True)
    assert (back.returncode, back.stdout) == (0, f"@@restored_to={victim}\nok\n"), back.stderr
    assert victim.read_text() == "echo boom" and (victim.stat().st_mode & 0o777) == 0o750


# `[ -f ]` und `chmod` folgen symbolischen Links, `mv` verschiebt nur den
# Link -- als root landete chmod 000 so auf dem Linkziel (z. B. /etc/shadow).
@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine echte POSIX-Shell")
def test_quarantine_refuses_a_symlink_and_leaves_its_target_alone(tmp_path, monkeypatch):
    monkeypatch.setattr(av, "QUARANTINE_DIR", str(tmp_path / "q"))
    system_file = tmp_path / "shadow"
    system_file.write_text("root:x:1\n")
    system_file.chmod(0o640)
    link = tmp_path / "evil.sh"
    link.symlink_to(system_file)
    out = subprocess.run(["sh", "-c", av.quarantine_command(str(link), "f1_evil.sh")], capture_output=True, text=True,
                         env=_finds_everything(tmp_path), check=False)
    assert out.returncode == 5
    assert "Verknüpfung" in av.helper_text(out.stdout)
    assert (system_file.stat().st_mode & 0o777) == 0o640 and system_file.read_text() == "root:x:1\n"
    assert not os.path.lexists(tmp_path / "q" / "f1_evil.sh")


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine echte POSIX-Shell")
def test_quarantine_catches_a_file_swapped_for_a_symlink_right_before_mv(tmp_path, monkeypatch):
    import shutil

    monkeypatch.setattr(av, "QUARANTINE_DIR", str(tmp_path / "q"))
    system_file = tmp_path / "sudo"
    system_file.write_text("#!/bin/sh\n")
    system_file.chmod(0o755)
    victim = tmp_path / "evil.sh"
    victim.write_text("echo boom")
    # Ein mv, das nach der Prüfung am Ort (wie ein Angreifer im richtigen Moment) die Datei gegen einen Link tauscht.
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "mv").write_text(
        f'#!/bin/sh\nfor a; do [ "$a" = ./evil.sh ] && {{ rm -f ./evil.sh; ln -s "$VICTIM" ./evil.sh; }}; done\n'
        f'exec {shutil.which("mv")} "$@"\n'
    )
    (bindir / "mv").chmod(0o755)
    env = {**_finds_everything(tmp_path, bindir), "VICTIM": str(system_file)}
    out = subprocess.run(["sh", "-c", av.quarantine_command(str(victim), "f1_evil.sh")], capture_output=True, text=True,
                         env=env, check=False)
    assert out.returncode == 5, out.stdout + out.stderr
    assert av.helper_text(out.stdout).strip() == av.SYMLINK_SWAPPED
    assert (system_file.stat().st_mode & 0o777) == 0o755
    assert not os.path.lexists(tmp_path / "q" / "f1_evil.sh")


# `chmod` trifft den Inode, nicht den Namen: Ein Hardlink auf eine Systemdatei, im Rennen zwischen Pruefung und `mv`
# an den Namen der Fundstelle gehaengt, landet beim `mv` (gleiches Dateisystem) als weiterer Name derselben Datei im
# Tresor -- und `chmod 000` machte die Systemdatei unlesbar.
@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine echte POSIX-Shell")
def test_quarantine_catches_a_file_swapped_for_a_hardlink_right_before_mv(tmp_path, monkeypatch):
    monkeypatch.setattr(av, "QUARANTINE_DIR", str(tmp_path / "q"))
    system_file = tmp_path / "shadow"
    system_file.write_text("root:x:1\n")
    system_file.chmod(0o640)
    victim = tmp_path / "evil.sh"
    victim.write_text("echo boom")
    # Ein mv, das nach der Prüfung am Ort (wie ein Angreifer im richtigen Moment) den Namen gegen einen Hardlink auf die
    # Systemdatei tauscht.
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "mv").write_text(
        f'#!/bin/sh\nfor a; do [ "$a" = ./evil.sh ] && {{ rm -f ./evil.sh; ln "$VICTIM" ./evil.sh; }}; done\n'
        f'exec {shutil.which("mv")} "$@"\n'
    )
    (bindir / "mv").chmod(0o755)
    env = {**_finds_everything(tmp_path, bindir), "VICTIM": str(system_file)}
    out = subprocess.run(["sh", "-c", av.quarantine_command(str(victim), "f1_evil.sh")], capture_output=True, text=True,
                         env=env, check=False)
    assert out.returncode == 5, out.stdout + out.stderr
    assert av.helper_text(out.stdout).strip() == av.HARDLINK_SWAPPED
    assert (system_file.stat().st_mode & 0o777) == 0o640 and system_file.read_text() == "root:x:1\n"  # nichts angefasst
    assert system_file.stat().st_nlink == 1  # der Name im Tresor ist wieder weg
    assert not os.path.lexists(tmp_path / "q" / "f1_evil.sh")


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine echte POSIX-Shell")
def test_quarantine_refuses_a_file_that_already_has_a_second_name(tmp_path, monkeypatch):
    """Der harmlose Fall (zweiter Name schon vor der Quarantaene): Es wird nichts verschoben, nichts entfernt,
    nichts umgestellt -- nur die Meldung, dass die Datei weitere Namen hat."""
    monkeypatch.setattr(av, "QUARANTINE_DIR", str(tmp_path / "q"))
    system_file = tmp_path / "shadow"
    system_file.write_text("root:x:1\n")
    system_file.chmod(0o640)
    victim = tmp_path / "evil.sh"
    os.link(system_file, victim)
    out = subprocess.run(["sh", "-c", av.quarantine_command(str(victim), "f1_evil.sh")], capture_output=True, text=True,
                         env=_finds_everything(tmp_path), check=False)
    assert out.returncode == 5, out.stdout + out.stderr
    assert av.helper_text(out.stdout).strip() == av.HARDLINK_REFUSED
    assert victim.exists() and system_file.exists() and system_file.stat().st_nlink == 2
    assert (system_file.stat().st_mode & 0o777) == 0o640
    assert not os.path.lexists(tmp_path / "q" / "f1_evil.sh")


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine echte POSIX-Shell")
def test_quarantine_still_moves_a_file_with_a_single_name(tmp_path, monkeypatch):
    """Der Gegenpart: Eine normale Datei (ein Name) wird wie bisher verschoben und gesperrt, die Rechte gemerkt."""
    monkeypatch.setattr(av, "QUARANTINE_DIR", str(tmp_path / "q"))
    victim = tmp_path / "evil.sh"
    victim.write_text("echo boom")
    victim.chmod(0o751)
    out = subprocess.run(["sh", "-c", av.quarantine_command(str(victim), "f1_evil.sh")], capture_output=True, text=True,
                         env=_finds_everything(tmp_path), check=False)
    assert out.returncode == 0, out.stdout + out.stderr
    assert av.parse_mode(out.stdout) == "0751" and not victim.exists()
    assert ((tmp_path / "q" / "f1_evil.sh").stat().st_mode & 0o777) == 0


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine echte POSIX-Shell")
def test_quarantine_refuses_when_a_parent_folder_became_a_symlink(tmp_path, monkeypatch):
    """Tausch des ORDNERS nach dem Scan (/home/u/d -> /etc): die Pruefung auf den
    letzten Pfadteil sieht dann eine echte Datei -- verschoben wuerde /etc/shadow."""
    monkeypatch.setattr(av, "QUARANTINE_DIR", str(tmp_path / "q"))
    etc = tmp_path / "etc"
    etc.mkdir()
    shadow = etc / "shadow"
    shadow.write_text("root:x:1\n")
    shadow.chmod(0o640)
    home = tmp_path / "home"
    home.mkdir()
    (home / "d").symlink_to(etc)
    found = home / "d" / "shadow"  # so hat clamscan den Fund gemeldet, als d noch ein Ordner war
    for shell in ("sh", "bash"):
        out = subprocess.run([shell, "-c", av.quarantine_command(str(found), "f1_shadow")], capture_output=True, text=True,
                             env=_finds_everything(tmp_path), check=False)
        assert out.returncode == 5, out.stdout + out.stderr
        assert "Verknüpfung" in av.helper_text(out.stdout)
        assert shadow.read_text() == "root:x:1\n" and (shadow.stat().st_mode & 0o777) == 0o640
        assert not os.path.lexists(tmp_path / "q" / "f1_shadow")


def test_quarantine_command_rejects_paths_without_a_file_name():
    for bad in ("/tmp/", "/tmp/.", "/tmp/..", "tmp/x"):
        with pytest.raises(ValueError):
            av.quarantine_command(bad, "f1_x")


@pytest.mark.parametrize("name", ["", ".herkunft", "../x", "a/b", "f1 x", "f1_x\n"])
def test_quarantine_command_refuses_names_the_helper_refuses(name):
    with pytest.raises(ValueError, match="Name in der Quarantäne"):
        av.quarantine_command("/tmp/evil.sh", name)


@pytest.mark.parametrize("finding_id", ["../../etc/cron.d/x", ".herkunft", "a/b", ""])
def test_a_forged_finding_id_still_gives_a_name_inside_the_quarantine(finding_id):
    name = av.quarantine_name(finding_id, "/tmp/evil.sh")
    assert re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9._-]*", name) and "/" not in name
    av.quarantine_command("/tmp/evil.sh", name)


@pytest.mark.parametrize("finding_id", ["f_0123456789abcdef", "019a1b2c-3d4e-7f80-9a1b-2c3d4e5f6a7b"])
def test_a_finding_id_from_deck_stays_as_it_is(finding_id):
    assert av.quarantine_name(finding_id, "/tmp/evil.sh") == f"{finding_id}_evil.sh"


def test_without_the_bundled_helper_nothing_is_moved(monkeypatch, tmp_path):
    monkeypatch.setattr(av, "_QUARANTINE_SH", None)
    monkeypatch.setattr(av, "_RESTORE_SH", None)
    with pytest.raises(ValueError, match="docker compose pull"):
        av.quarantine_command("/tmp/evil.sh", "f_1_evil.sh")
    with pytest.raises(ValueError, match="docker compose pull"):
        av.restore_command(f"{av.QUARANTINE_DIR}/f_1_evil.sh")
    cut = tmp_path / "shield-root.sh"
    cut.write_text(av.HELPER_FILE.read_text(encoding="ascii").replace("\nconfirm_finding() {", "\nconfirm_finding_alt() {"))
    monkeypatch.setattr(av, "HELPER_FILE", cut)
    assert av._helper_functions(["die", "confirm_finding"]) is None
    assert av._helper_functions(["die"]) is not None


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine echte POSIX-Shell")
def test_restore_refuses_when_the_original_folder_became_a_symlink(tmp_path):
    """Wiederherstellen laeuft als root und behaelt Besitzer und Rechte: zeigt der
    Ordner inzwischen z. B. auf /etc/profile.d, laege die Datei sonst dort."""
    qdir = tmp_path / "q"
    qdir.mkdir()
    qfile = qdir / "f1_evil.sh"
    qfile.write_text("echo boom")
    qfile.chmod(0)
    profile_d = tmp_path / "etc" / "profile.d"
    profile_d.mkdir(parents=True)
    home = tmp_path / "home"
    home.mkdir()
    (home / "d").symlink_to(profile_d)
    for shell in ("sh", "bash"):
        out = _run_restore(qfile, home / "d" / "evil.sh", shell=shell)
        assert out.returncode == 5, out.stdout + out.stderr
        assert "Verknüpfung" in out.stdout
        assert list(profile_d.iterdir()) == [] and qfile.exists()


def _restore_command(qfile, target, mode):
    """`restore_command` mit dem Ordner von `qfile` als Quarantäne; Ort und Rechte stehen wie nach `quarantine` in deren
    Ablage."""
    qfile.parent.chmod(0o700)
    record = qfile.parent / av.ORIGIN_DIR_NAME
    record.mkdir(mode=0o700, exist_ok=True)
    (record / qfile.name).write_text(f"{mode}\n{target}\n")
    with mock.patch.object(av, "QUARANTINE_DIR", str(qfile.parent)):
        return av.restore_command(str(qfile))


def _restore_setup(tmp_path, name="evil.sh"):
    qdir = tmp_path / "q"
    qdir.mkdir()
    qfile = qdir / f"f1_{name}"
    qfile.write_text("echo boom")
    qfile.chmod(0)
    home = tmp_path / "home"
    home.mkdir()
    return qfile, home


def _assert_still_quarantined(qfile):
    """Die Datei liegt unveraendert und mit Modus 000 im Tresor. Lesen geht erst nach `chmod`: Als normaler
    Benutzer (CI) scheitert `read_text()` auf einer Datei mit Modus 000, nur root darf sie trotzdem lesen."""
    assert (qfile.stat().st_mode & 0o777) == 0
    qfile.chmod(0o600)
    assert qfile.read_text() == "echo boom"


def _shim_bin(tmp_path, tool, body):
    """Ein eigenes Werkzeug vor dem echten im PATH: `body` laeuft in der Shell, das echte steht in $REAL."""
    real = shutil.which(tool)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    script = bin_dir / tool
    script.write_text(f'#!/bin/sh\nREAL={real}\n{body}\n')
    script.chmod(0o755)
    return {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"}


def _run_restore(qfile, target, env=None, mode="755", shell="sh"):
    done = subprocess.run([shell, "-c", _restore_command(qfile, target, mode)],
                          capture_output=True, text=True, check=False, env=env)
    done.stdout = av.helper_text(done.stdout)
    return done


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine echte POSIX-Shell")
def test_restore_never_follows_a_link_planted_between_check_and_move(tmp_path):
    """Der Benutzer legt `./name` als Verknuepfung auf einen Ordner an, nachdem die Shell geprueft hat
    (hier: im chmod davor). Ohne `mv -T` laege die Datei als root verschoben im fremden Ordner."""
    qfile, home = _restore_setup(tmp_path)
    profile_d = tmp_path / "etc" / "profile.d"
    profile_d.mkdir(parents=True)
    env = _shim_bin(tmp_path, "chmod", f'"$REAL" "$@"; ln -sn {profile_d} {home}/evil.sh 2>/dev/null; true')
    out = _run_restore(qfile, home / "evil.sh", env)
    assert out.returncode == 4, out.stdout + out.stderr
    assert "nichts überschrieben" in out.stdout
    assert list(profile_d.iterdir()) == []
    assert (home / "evil.sh").is_symlink() and [p.name for p in home.iterdir()] == ["evil.sh"]
    _assert_still_quarantined(qfile)


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine echte POSIX-Shell")
@pytest.mark.parametrize("plant", ["ln -s /nonexistent/ziel {home}/evil.sh", "echo fremd > {home}/evil.sh"])
def test_restore_does_not_overwrite_what_appeared_in_the_gap(tmp_path, plant):
    qfile, home = _restore_setup(tmp_path)
    env = _shim_bin(tmp_path, "chmod", f'"$REAL" "$@"; {plant.format(home=home)} 2>/dev/null; true')
    out = _run_restore(qfile, home / "evil.sh", env)
    assert out.returncode == 4, out.stdout + out.stderr
    assert "nichts überschrieben" in out.stdout
    assert os.path.lexists(home / "evil.sh")
    if (home / "evil.sh").is_file():
        assert (home / "evil.sh").read_text() == "fremd\n"
    _assert_still_quarantined(qfile)
    assert [p.name for p in home.iterdir()] == ["evil.sh"]


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine echte POSIX-Shell")
@pytest.mark.parametrize("fake_mv", ["exit 0", "echo 'mv: unrecognized option' >&2; exit 1"])
def test_restore_reports_failure_when_mv_moved_nothing(tmp_path, fake_mv):
    """Aeltere mv und BusyBox melden bei `-n` Erfolg, ohne zu verschieben, oder kennen die Optionen nicht."""
    qfile, home = _restore_setup(tmp_path)
    env = _shim_bin(tmp_path, "mv", fake_mv)
    out = _run_restore(qfile, home / "evil.sh", env)
    assert out.returncode == 4 and "ok" not in out.stdout.split()
    assert qfile.exists() and (qfile.stat().st_mode & 0o777) == 0
    assert list(home.iterdir()) == []


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine echte POSIX-Shell")
def test_restore_does_not_overwrite_an_existing_file(tmp_path):
    qfile, home = _restore_setup(tmp_path)
    (home / "evil.sh").write_text("meins")
    out = _run_restore(qfile, home / "evil.sh")
    assert out.returncode == 4, out.stdout + out.stderr
    assert (home / "evil.sh").read_text() == "meins" and qfile.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine echte POSIX-Shell")
def test_restore_does_not_create_folders_behind_a_linked_parent(tmp_path):
    """`mkdir -p` folgte der Verknuepfung und legte als root Ordner an fremden Stellen an."""
    qfile, home = _restore_setup(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (home / "d").symlink_to(elsewhere)
    out = _run_restore(qfile, home / "d" / "neu" / "evil.sh")
    assert out.returncode == 3, out.stdout + out.stderr
    assert list(elsewhere.iterdir()) == [] and qfile.exists()
    # Auch ohne Verknuepfung wird ein fehlender Ursprungsordner nicht angelegt.
    out = _run_restore(qfile, home / "fehlt" / "evil.sh")
    assert out.returncode == 3 and "Ursprungsordner" in out.stdout
    assert not (home / "fehlt").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine echte POSIX-Shell")
@pytest.mark.parametrize("shell", ["sh", "bash"])
def test_restore_refuses_a_linked_parent_with_an_existing_subfolder(tmp_path, shell):
    """Der Verknuepfung `home/d` folgt `cd -P` ohne Fehler, wenn dahinter schon ein Unterordner liegt
    (`elsewhere/sub`). Nur der Vergleich mit `pwd -P` faengt das ab: nichts angelegt, nichts verschoben."""
    qfile, home = _restore_setup(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    (elsewhere / "sub").mkdir(parents=True)
    (home / "d").symlink_to(elsewhere)
    target = home / "d" / "sub" / "evil.sh"
    out = _run_restore(qfile, target, shell=shell)
    assert out.returncode == 5, out.stdout + out.stderr
    assert "Verknüpfung" in out.stdout
    assert list((elsewhere / "sub").iterdir()) == [] and [p.name for p in elsewhere.iterdir()] == ["sub"]
    assert [p.name for p in home.iterdir()] == ["d"]
    _assert_still_quarantined(qfile)


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine echte POSIX-Shell")
@pytest.mark.parametrize("session_umask", ["0177", "0277", "077"])
def test_restore_does_not_depend_on_the_umask_of_the_session(tmp_path, session_umask):
    """`mktemp -d` legt den Zwischenordner mit der umask an; ohne Leserecht für den Besitzer ging kein `cd` hinein."""
    qfile, home = _restore_setup(tmp_path)
    out = subprocess.run(["sh", "-c", f"umask {session_umask}; " + _restore_command(qfile, home / "evil.sh", "640")],
                         capture_output=True, text=True, check=False)
    assert out.returncode == 0 and av.parse_restored_to(out.stdout) == str(home / "evil.sh"), out.stdout + out.stderr
    assert ((home / "evil.sh").stat().st_mode & 0o777) == 0o640


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine echte POSIX-Shell")
def test_restore_sets_the_mode_and_keeps_the_content(tmp_path):
    qfile, home = _restore_setup(tmp_path)
    out = _run_restore(qfile, home / "evil.sh", mode="640")
    assert out.returncode == 0 and av.parse_restored_to(out.stdout) == str(home / "evil.sh"), out.stdout + out.stderr
    assert (home / "evil.sh").read_text() == "echo boom" and ((home / "evil.sh").stat().st_mode & 0o777) == 0o640
    assert not qfile.exists() and [p.name for p in home.iterdir()] == ["evil.sh"]


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine echte POSIX-Shell")
@pytest.mark.parametrize("name", [
    "mit leerzeichen.sh",
    "zeilen\numbruch.sh",
    "ende mit umbruch\n",
    "-rf",
    "--help",
    "-n evil.sh",
    "'; touch pwned #.sh",
    "$(touch pwned).sh",
    "`touch pwned`",
    "a*b?[c].sh",
])
def test_quarantine_and_restore_keep_odd_file_and_folder_names_intact(tmp_path, monkeypatch, name):
    """Leerzeichen, Zeilenumbrueche, ein fuehrender Bindestrich und Shell-Zeichen stehen in Datei- und Ordnername
    nur als Text im Befehl: weder Quarantaene noch Wiederherstellen fuehren sie aus oder halten sie fuer Optionen."""
    monkeypatch.setattr(av, "QUARANTINE_DIR", str(tmp_path / "q"))
    folder = tmp_path / "ordner mit -x und\numbruch"
    folder.mkdir()
    victim = folder / name
    victim.write_text("echo boom")
    victim.chmod(0o750)
    bystander = folder / "daneben.txt"
    bystander.write_text("bleibt")
    for shell in ("sh", "bash"):
        qname = av.quarantine_name("f1", str(victim))
        out = subprocess.run([shell, "-c", av.quarantine_command(str(victim), qname)],
                             capture_output=True, text=True, check=False, cwd=tmp_path, env=_finds_everything(tmp_path))
        assert out.returncode == 0, out.stdout + out.stderr
        assert av.parse_mode(out.stdout) == "0750"
        assert not os.path.lexists(victim) and bystander.read_text() == "bleibt"
        qfile = tmp_path / "q" / qname
        back = subprocess.run([shell, "-c", av.restore_command(str(qfile))],
                              capture_output=True, text=True, check=False, cwd=tmp_path)
        assert back.returncode == 0 and av.parse_restored_to(back.stdout) == str(victim), back.stdout + back.stderr
        assert victim.read_text() == "echo boom" and (victim.stat().st_mode & 0o777) == 0o750
        assert not qfile.exists()
        assert sorted(p.name for p in folder.iterdir()) == sorted([name, "daneben.txt"])
    assert not (tmp_path / "pwned").exists() and not (folder / "pwned").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine echte POSIX-Shell")
@pytest.mark.parametrize("swap, left", [
    # Zwischenordner umbenennen und eine Verknuepfung auf einen anderen Ordner an seine Stelle legen
    # (die Verknuepfung gehoert dem Benutzer und bleibt, rmdir loest keine Verknuepfung auf)
    ('mv "$D" "$D.weg"; ln -s {elsewhere} "$D"', 2),
    # einen eigenen Ordner an seine Stelle legen (gehoert nicht root bzw. hat andere Rechte):
    # der leere Ordner wird wieder entfernt, nur das umbenannte Original bleibt
    ('mv "$D" "$D.weg"; mkdir -m 755 "$D"', 1),
])
def test_restore_refuses_a_swapped_stage_folder(tmp_path, swap, left):
    qfile, home = _restore_setup(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    env = _shim_bin(tmp_path, "mktemp", f'D=$("$REAL" "$@") || exit 1; {swap.format(elsewhere=elsewhere)}; echo "$D"')
    out = _run_restore(qfile, home / "evil.sh", env)
    assert out.returncode == 5 and "Zwischenordner" in out.stdout, out.stdout + out.stderr
    assert list(elsewhere.iterdir()) == [] and not os.path.lexists(home / "evil.sh")
    assert len(list(home.iterdir())) == left, sorted(p.name for p in home.iterdir())
    _assert_still_quarantined(qfile)


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine echte POSIX-Shell")
@pytest.mark.parametrize("chmod_to", ["755", "775", "2770", "1700"])
def test_restore_removes_the_stage_folder_when_its_check_fails(tmp_path, chmod_to):
    """Scheitert die Pruefung des Zwischenordners (hier: andere Rechte als 700 bzw. 2700), darf im
    Ursprungsordner kein leerer `.nodvard-wiederherstellen.*` zurueckbleiben, auch nicht bei jedem Versuch ein neuer."""
    qfile, home = _restore_setup(tmp_path)
    env = _shim_bin(tmp_path, "mktemp", f'D=$("$REAL" "$@") || exit 1; chmod {chmod_to} "$D"; echo "$D"')
    for _ in range(2):
        out = _run_restore(qfile, home / "evil.sh", env)
        assert out.returncode == 5 and "Zwischenordner" in out.stdout, out.stdout + out.stderr
        assert list(home.iterdir()) == []
    _assert_still_quarantined(qfile)


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine echte POSIX-Shell")
@pytest.mark.parametrize("shell", ["sh", "bash"])
def test_restore_works_in_a_setgid_folder(tmp_path, shell):
    """In einem Ordner mit gesetztem Gruppen-Bit (setgid, z. B. Gruppen-Freigaben) erbt auch `mktemp -d` das Bit:
    `stat` meldet dann 2700 statt 700. Das ist derselbe Ordner nur fuer root und muss durchgehen."""
    qfile, home = _restore_setup(tmp_path)
    home.chmod(0o2755)
    probe = home / "probe"
    probe.mkdir(mode=0o700)
    inherited = bool(probe.stat().st_mode & 0o2000)
    probe.rmdir()
    if not inherited:
        pytest.skip("dieses Dateisystem vererbt das Gruppen-Bit nicht")
    out = _run_restore(qfile, home / "evil.sh", mode="750", shell=shell)
    assert out.returncode == 0 and av.parse_restored_to(out.stdout) == str(home / "evil.sh"), out.stdout + out.stderr
    assert (home / "evil.sh").read_text() == "echo boom" and ((home / "evil.sh").stat().st_mode & 0o777) == 0o750
    assert not qfile.exists() and [p.name for p in home.iterdir()] == ["evil.sh"]


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine echte POSIX-Shell")
def test_restore_works_across_file_systems(tmp_path):
    """Liegt die Quarantaene auf einem anderen Dateisystem, ist `mv` ein Kopieren und Loeschen."""
    shm = Path("/dev/shm")
    if not shm.is_dir() or not os.access(shm, os.W_OK) or shm.stat().st_dev == tmp_path.stat().st_dev:
        pytest.skip("kein zweites Dateisystem zur Hand")
    qdir = Path(tempfile.mkdtemp(dir=shm))
    try:
        qfile = qdir / "f1_evil.sh"
        qfile.write_text("echo boom")
        qfile.chmod(0)
        home = tmp_path / "home"
        home.mkdir()
        other = tmp_path / "other"
        other.mkdir()
        (home / "link.sh").symlink_to(other)
        out = _run_restore(qfile, home / "evil.sh", mode="750")
        assert out.returncode == 0, out.stdout + out.stderr
        assert (home / "evil.sh").read_text() == "echo boom" and ((home / "evil.sh").stat().st_mode & 0o777) == 0o750
        assert not qfile.exists()
        # Eine Verknuepfung am Ziel wird auch beim Kopieren nicht durchlaufen.
        qfile.write_text("echo zwei")
        qfile.chmod(0)
        out = _run_restore(qfile, home / "link.sh")
        assert out.returncode == 4 and list(other.iterdir()) == [] and qfile.exists()
    finally:
        shutil.rmtree(qdir, ignore_errors=True)


_UNSAFE_MV = """#!{python}
# Ein mv wie BusyBox oder uutils vor 0.10: Zwischen Dateisystemen wird ueber den Pfad kopiert (folgt einer
# Verknuepfung, Rechte per chmod auf den Pfad). Als anderes Dateisystem gilt hier alles zwischen {qdir} und dem Rest.
# Beim ersten Kopieren legt "der Benutzer" genau in der Luecke nach der Pruefung {plant} an.
import os, sys
args = [a for a in sys.argv[1:] if not a.startswith("-")]
src, dst = args
if os.path.lexists(dst):
    sys.exit(0)  # -n: nichts tun, trotzdem Erfolg
if src.startswith({qdir!r}) == os.path.abspath(dst).startswith({qdir!r}):
    os.rename(src, dst)
    sys.exit(0)
if not os.path.exists({marker!r}):
    open({marker!r}, "w").close()
    os.symlink({link_to!r}, {plant!r})
mode = os.stat(src).st_mode & 0o7777
with open(src, "rb") as r, open(dst, "wb") as w:
    w.write(r.read())
os.chmod(dst, mode)
os.unlink(src)
"""


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine echte POSIX-Shell")
def test_restore_is_safe_with_an_mv_that_copies_through_links(tmp_path):
    """Liegt die Quarantaene auf einem anderen Dateisystem, kopiert `mv`. BusyBox und uutils (Ubuntu 26.04 ohne
    Updates) legen dabei ueber den Pfad an bzw. setzen die Rechte ueber den Pfad: Legt der Benutzer in seinem Ordner
    `./name` als Verknuepfung an, schrieb root den Inhalt ins Linkziel. Kopiert wird deshalb nur in einen Ordner,
    der allein root gehoert."""
    qfile, home = _restore_setup(tmp_path)
    profile_d = tmp_path / "etc" / "profile.d"
    profile_d.mkdir(parents=True)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    shim = bin_dir / "mv"
    shim.write_text(_UNSAFE_MV.format(python=sys.executable, qdir=str(qfile.parent) + "/", plant=str(home / "evil.sh"),
                                      link_to=str(profile_d / "evil.sh"), marker=str(tmp_path / "geplant")))
    shim.chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"}
    out = _run_restore(qfile, home / "evil.sh", env, mode="666")
    assert (tmp_path / "geplant").exists()
    assert list(profile_d.iterdir()) == []
    assert out.returncode == 4, out.stdout + out.stderr
    assert (home / "evil.sh").is_symlink() and sorted(p.name for p in home.iterdir()) == ["evil.sh"]
    _assert_still_quarantined(qfile)


def test_watch_command_runs_without_clamav_hits(tmp_path):
    out = subprocess.run(["sh", "-c", av.build_watch_command([str(tmp_path)], minutes=5, mark=MARK)], capture_output=True, text=True)
    assert "Scanned files: 0" in out.stdout and f"{MARK}0" in out.stdout


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine echte POSIX-Shell")
@pytest.mark.parametrize("kind", ["scan", "watch"])
def test_malware_with_a_mark_in_its_file_name_is_found_in_a_real_shell(tmp_path, kind):
    """Mit echter Shell (Schnell-/Tiefenscan und Waechter): Dateien mit der alten festen
    Marke und mit einer geratenen neuen Marke im Namen werden trotzdem als Fund gemeldet."""
    watched = tmp_path / "watched"
    watched.mkdir()
    old = watched / "evil@@nexus-rc=0"
    forged = watched / f"evil2{FORGED}0"
    for f in (old, forged):
        f.write_text("x")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    # clamscan-Attrappe: meldet jede Datei (aus --file-list oder unter dem letzten Argument) als Fund.
    (bin_dir / "clamscan").write_text(
        "#!/bin/sh\n"
        'for a in "$@"; do case "$a" in --file-list=*) list="${a#--file-list=}";; esac; last="$a"; done\n'
        'if [ -n "$list" ]; then files=$(cat "$list"); else files=$(find "$last" -type f); fi\n'
        'n=0; for f in $files; do echo "$f: Win.Test.EICAR_HC-1 FOUND"; n=$((n+1)); done\n'
        'echo; echo "----------- SCAN SUMMARY -----------"; echo "Scanned files: $n"; echo "Infected files: $n"\n'
        "exit 1\n"
    )
    (bin_dir / "clamscan").chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}"}
    mark = av.new_rc_mark()
    cmd = (av.build_scan_command([str(watched)], mark=mark) if kind == "scan"
           else av.build_watch_command([str(watched)], minutes=5, mark=mark))
    out = subprocess.run(["/bin/sh", "-c", cmd], capture_output=True, text=True, env=env, timeout=60, check=False)
    assert out.stdout.rstrip().splitlines()[-1] == f"{mark}1", out.stdout + out.stderr
    res = av.parse_scan_output(out.stdout, mark)
    assert res.status == "infected" and res.files_scanned == 2, out.stdout + out.stderr
    assert sorted(path for path, _sig in res.findings) == sorted([str(old), str(forged)])


def _raw_name_clamscan(bin_dir: Path) -> None:
    """clamscan-Attrappe wie das echte ClamAV: Fund-Zeilen mit dem Dateinamen UNVERAENDERT (auch mit
    Zeilenumbruch, Wagenruecklauf, ...), aus `--file-list` (je Zeile ein Name) oder rekursiv unter dem
    letzten Argument."""
    bin_dir.mkdir(exist_ok=True)
    (bin_dir / "clamscan").write_text(
        "#!/bin/sh\n"
        'for a in "$@"; do case "$a" in --file-list=*) list="${a#--file-list=}";; --no-summary) nosum=1;; esac; last="$a"; done\n'
        'if [ -n "$list" ]; then\n'
        '  while IFS= read -r f; do printf \'%s: Win.Test.EICAR_HC-1 FOUND\\n\' "$f"; done < "$list"\n'
        '  n=$(wc -l < "$list" | tr -d \' \')\n'
        "else\n"
        "  find \"$last\" -type f -exec sh -c 'printf \"%s: Win.Test.EICAR_HC-1 FOUND\\n\" \"$1\"' _ {} \\;\n"
        "  n=$(find \"$last\" -type f -exec printf x \\; | wc -c)\n"
        "fi\n"
        '[ -n "$nosum" ] || { echo; echo "----------- SCAN SUMMARY -----------"; echo "Scanned files: $n"; echo "Infected files: $n"; }\n'
        "exit 1\n"
    )
    (bin_dir / "clamscan").chmod(0o755)


def _run_raw(tmp_path: Path, cmd: str) -> str:
    home = tmp_path / "home"  # nie der echte Heimatordner: ohne root legt die Sperre dort ihren Ordner an
    home.mkdir(exist_ok=True)
    env = {**os.environ, "PATH": f"{tmp_path / 'bin'}:{os.environ.get('PATH', '/usr/bin:/bin')}", "HOME": str(home)}
    out = subprocess.run(["/bin/sh", "-c", cmd], capture_output=True, env=env, timeout=60, check=False)
    return out.stdout.decode("utf-8", "replace")  # wie `core.ssh.run`: Bytes, kein Newline-Umbau


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine echte POSIX-Shell")
@pytest.mark.parametrize("kind", ["scan", "watch"])
@pytest.mark.parametrize("char", ["\r", "\x0c", "\u2028", "\x85", "\x1b[2J"], ids=["CR", "FF", "LS", "NEL", "ESC"])
def test_malware_with_a_control_character_in_its_name_is_found_in_a_real_shell(tmp_path, kind, char):
    """Ein Schadprogramm mit Wagenruecklauf, Seitenvorschub, U+2028 oder ESC im Namen wird gefunden: Die Auswertung
    trennt Zeilen nur am Zeilenvorschub (`splitlines()` risse die Fund-Zeile entzwei, und der Fund bliebe unsichtbar)."""
    watched = tmp_path / "watched"
    watched.mkdir()
    evil = watched / f"evil{char}name"
    evil.write_text("x")
    _raw_name_clamscan(tmp_path / "bin")
    mark = av.new_rc_mark()
    cmd = (av.build_scan_command([str(watched)], mark=mark) if kind == "scan"
           else av.build_watch_command([str(watched)], minutes=5, mark=mark))
    out = _run_raw(tmp_path, cmd)
    res = av.parse_scan_output(out, mark)
    # Wagenruecklauf im Namen: ein Scan liest die Fund-Zeile eindeutig. Der Waechter gibt solche Dateien aber nicht in
    # die Liste (ClamAV schneidet dort ein CR am Zeilenende ab), sondern prueft sie einzeln: der Fund ist da,
    # aber nicht eindeutig lesbar (keine automatische Quarantaene, siehe `test_watch_checks_files_with_a_line_break...`).
    unreliable = kind == "watch" and char == "\r"
    assert (res.status, res.unreliable, res.findings) == (
        "infected", unreliable, [(str(evil), "Win.Test.EICAR_HC-1")]), out


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine echte POSIX-Shell")
def test_a_line_break_in_a_directory_name_cannot_forge_a_finding_in_a_real_shell(tmp_path):
    """Ordner `q<LF>` mit darin `<Pfad der Opferdatei>`: In der Ausgabe steht dann eine Zeile
    `<Opferdatei>: Sig FOUND`. Der Lauf ist `infected`, aber nicht verlaesslich."""
    watched = tmp_path / "watched"
    victim = tmp_path / "etc" / "victim.conf"
    victim.parent.mkdir()
    victim.write_text("wichtig")
    trick = Path(f"{watched}/q\n{victim}")  # Ordner "q\n", darin der Pfad der Opferdatei
    trick.parent.mkdir(parents=True)
    trick.write_text("x")
    other = watched / "x\nyy"  # ... und ein Name, dessen Ende nach keinem Pfad aussieht
    other.write_text("x")
    _raw_name_clamscan(tmp_path / "bin")
    mark = av.new_rc_mark()
    out = _run_raw(tmp_path, av.build_scan_command([str(watched)], mark=mark))
    assert f"\n{victim}: Win.Test.EICAR_HC-1 FOUND\n" in out  # die Faelschung steht wirklich so in der Ausgabe
    res = av.parse_scan_output(out, mark)
    assert (res.status, res.unreliable, res.infected) == ("infected", True, 2), out


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine echte POSIX-Shell")
@pytest.mark.parametrize("kind", ["scan", "watch"])
def test_a_clean_run_is_still_clean_with_a_random_mark_in_a_real_shell(tmp_path, kind):
    """Der Gegenpart: Auch Dateien mit Marken im Namen machen einen sauberen Lauf nicht rot."""
    watched = tmp_path / "watched"
    watched.mkdir()
    (watched / "harmlos@@nexus-rc=0").write_text("x")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "clamscan").write_text("#!/bin/sh\necho 'Scanned files: 1'\necho 'Infected files: 0'\nexit 0\n")
    (bin_dir / "clamscan").chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}"}
    mark = av.new_rc_mark()
    cmd = (av.build_scan_command([str(watched)], mark=mark) if kind == "scan"
           else av.build_watch_command([str(watched)], minutes=5, mark=mark))
    out = subprocess.run(["/bin/sh", "-c", cmd], capture_output=True, text=True, env=env, timeout=60, check=False)
    res = av.parse_scan_output(out.stdout, mark)
    assert (res.status, res.files_scanned, res.findings) == ("clean", 1, []), out.stdout + out.stderr


# --- Waechter: Dateinamen mit Zeilenumbruch oder Wagenruecklauf ------------------------------------------
# `--file-list` kennt nur "ein Pfad je Zeile". Ein Name mit Zeilenumbruch zerriss in der Liste in
# Bruchstuecke, ClamAV meldete "Can't access file" (Code 2), und der Lauf galt als sauber -- die echte Datei
# wurde nie geprueft.

_CLAMAV_LIKE = r"""#!/bin/sh
# clamscan/clamdscan wie das echte ClamAV (Quelltext clamscan/manager.c, clamdscan/proto.c, common/misc.c), soweit es hier
# zaehlt: --file-list liest zeilenweise mit `fgets(buff, 1024, ...)` (hoechstens 1023 Zeichen je Lesevorgang, der Rest einer
# laengeren Zeile ist ein eigener Eintrag) und schneidet am Zeilenende CR/LF ab (Dateien auf der Kommandozeile werden dann
# ignoriert). Eine nicht vorhandene Datei gibt bei clamscan zuerst `perror` auf stderr ("<Pfad>: No such file or directory"),
# dann "WARNING: <Pfad>: Can't access file" (Code 2), bei clamdscan nur "ERROR: Can't access file <Pfad>" (Code 2).
# Inhalt "EICAR" gibt "<Pfad>: Win.Test.EICAR_HC-1 FOUND" und Code 1. Gibt es die Datei `@LOG@.resolve`, meldet der
# Fund den aufgeloesten Pfad (Symlinks ersetzt), wie ClamAV 1.0 und clamdscan.
if [ "${0##*/}" = clamdscan ] && [ "$1" = --ping ]; then exit 0; fi
nosum=; list=
for a in "$@"; do case "$a" in --file-list=*) list="${a#--file-list=}";; --no-summary) nosum=1;; esac; done
printf '%s\n' "${0##*/} $*" | sed 's/ \/[^ ]*$//' >> "@LOG@.calls"
n=0; inf=0; err=0
scan() {
  if [ -f "$1" ]; then
    n=$((n+1))
    if grep -q EICAR "$1" 2>/dev/null; then
      p=$1; [ -e "@LOG@.resolve" ] && p=$(readlink -f "$1")
      printf '%s: Win.Test.EICAR_HC-1 FOUND\n' "$p"; inf=$((inf+1))
    fi
  elif [ "${0##*/}" = clamdscan ]; then
    printf "ERROR: Can't access file %s\n" "$1"; err=1
  else
    printf '%s: No such file or directory\n' "$1" >&2
    printf "WARNING: %s: Can't access file\n" "$1"; err=1
  fi
}
if [ -n "$list" ]; then
  CR=$(printf '\r')
  LC_ALL=C awk '{ s = $0; while (length(s) >= 1023) { print substr(s, 1, 1023); s = substr(s, 1024) } print s }' "$list" > "@LOG@.cut"
  while IFS= read -r f || [ -n "$f" ]; do f=${f%"$CR"}; printf '%s\0' "$f" >> "@LOG@.list"; scan "$f"; done < "@LOG@.cut"
else
  for f in "$@"; do case "$f" in -*) ;; *) printf '%s\0' "$f" >> "@LOG@.args"; scan "$f";; esac; done
fi
if [ -z "$nosum" ]; then echo; echo "----------- SCAN SUMMARY -----------"; echo "Scanned files: $n"; echo "Infected files: $inf"; fi
[ "$inf" -gt 0 ] && exit 1
[ "$err" -gt 0 ] && exit 2
exit 0
"""


def _clamav_like(tmp_path: Path, *, clamd: bool = False) -> Path:
    """Attrappen `clamscan` (und mit `clamd` auch ein antwortendes `clamdscan`) in `tmp_path/bin`; die Dateiliste und
    die Argumente jedes Aufrufs landen NUL-getrennt in `tmp_path/log.list` und `tmp_path/log.args`."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for name in ("clamscan", "clamdscan") if clamd else ("clamscan",):
        (bin_dir / name).write_text(_CLAMAV_LIKE.replace("@LOG@", str(tmp_path / "log")))
        (bin_dir / name).chmod(0o755)
    return bin_dir


def _logged(tmp_path: Path, kind: str) -> list[str]:
    path = tmp_path / f"log.{kind}"
    return path.read_bytes().decode("utf-8", "replace").split("\0")[:-1] if path.exists() else []


def _run_watch_raw(tmp_path: Path, watched: Path, *, clamd: bool = False) -> tuple[str, str, av.ScanResult]:
    mark = av.new_rc_mark()
    cmd = av.build_watch_command([str(watched)], minutes=5, use_clamd=clamd, mark=mark)
    out = _run_raw(tmp_path, cmd)
    return out, mark, av.parse_scan_output(out, mark, roots=[str(watched)])


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine echte POSIX-Shell")
@pytest.mark.parametrize("clamd", [False, True], ids=["clamscan", "clamdscan"])
@pytest.mark.parametrize("name", ["evil\nname", "evil\r", "dir\n/evil"], ids=["LF", "trailing-CR", "LF-in-folder"])
def test_watch_checks_files_with_a_line_break_in_the_name_and_never_lists_them(tmp_path, clamd, name):
    """Die Datei mit Umbruch oder CR im Namen steht nie in der Liste (kein Bruchstueck kann ins Leere zeigen),
    sondern geht als Argument an einen eigenen clamscan. Schadsoftware darin wird gefunden: nicht sauber, und
    weil die Fund-Zeile roh im Text steht, nie als eindeutig lesbar (keine automatische Quarantaene)."""
    watched = tmp_path / "watched"
    (watched / "dir\n").mkdir(parents=True)
    normal = watched / "ok.sh"
    normal.write_text("echo hi")
    evil = watched / name
    evil.write_text("EICAR")
    _clamav_like(tmp_path, clamd=clamd)
    out, _mark, res = _run_watch_raw(tmp_path, watched, clamd=clamd)
    assert _logged(tmp_path, "list") == [str(normal)], out  # kein Bruchstueck, nur die normale Datei
    assert _logged(tmp_path, "args") == [str(evil)], out
    assert (res.status, res.unreliable) == ("infected", True), out
    assert res.files_scanned == 2 and not res.errors, out
    assert "Can't access" not in out
    # Der Fund-Lauf ist rot: Rueckgabecode 1.
    assert out.rstrip().endswith("=1"), out


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine echte POSIX-Shell")
@pytest.mark.parametrize("clamd", [False, True], ids=["clamscan", "clamdscan"])
def test_watch_does_not_report_clean_when_the_only_new_file_has_a_line_break_in_its_name(tmp_path, clamd):
    """Vorher: nur eine Datei, Name mit Umbruch -> Liste aus zwei Bruchstuecken, `clamscan` meldete Code 2 mit "Can't access",
    die Auswertung machte daraus "sauber" (clamdscan sogar bei genau einer Datei). Jetzt: Fund."""
    watched = tmp_path / "watched"
    watched.mkdir()
    (watched / "only\nfile").write_text("EICAR")
    _clamav_like(tmp_path, clamd=clamd)
    out, _mark, res = _run_watch_raw(tmp_path, watched, clamd=clamd)
    assert res.status == "infected" and res.unreliable, out
    assert _logged(tmp_path, "list") == []  # die Liste blieb leer, es gab nichts Gewoehnliches zu pruefen


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine echte POSIX-Shell")
@pytest.mark.parametrize("clamd", [False, True], ids=["clamscan", "clamdscan"])
def test_watch_with_a_harmless_line_break_name_stays_clean(tmp_path, clamd):
    """Der Gegenpart: eine harmlose Datei mit Umbruch im Namen (z. B. `Icon<CR>` von macOS) macht keinen Alarm
    und keinen Fehler -- sie wird geprueft und zaehlt mit."""
    watched = tmp_path / "watched"
    watched.mkdir()
    (watched / "ok.sh").write_text("echo hi")
    (watched / "Icon\r").write_text("harmlos")
    _clamav_like(tmp_path, clamd=clamd)
    out, _mark, res = _run_watch_raw(tmp_path, watched, clamd=clamd)
    assert (res.status, res.findings, res.errors, res.files_scanned) == ("clean", [], [], 2), out
    assert _logged(tmp_path, "args") == [str(watched / "Icon\r")]


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine echte POSIX-Shell")
def test_watch_without_odd_names_runs_exactly_as_before(tmp_path):
    """Ohne Sondernamen kein zweiter Lauf, keine Zusatzzeile und derselbe Code wie bisher: normale Funde und
    echte Rechteprobleme/verschwundene Dateien bleiben, was sie waren."""
    watched = tmp_path / "watched"
    watched.mkdir()
    (watched / "ok.sh").write_text("echo hi")
    (watched / "evil.sh").write_text("EICAR")
    _clamav_like(tmp_path)
    out, mark, res = _run_watch_raw(tmp_path, watched)
    assert _logged(tmp_path, "args") == [] and "Unusual file names" not in out
    assert (res.status, res.unreliable, res.findings, res.files_scanned) == (
        "infected", False, [(str(watched / "evil.sh"), "Win.Test.EICAR_HC-1")], 2), out
    assert out.rstrip().endswith(f"{mark}1")
    assert (tmp_path / "log.calls").read_text().count("clamscan") == 1  # genau ein clamscan-Start


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine echte POSIX-Shell")
def test_a_normal_unreadable_file_is_not_an_error_with_or_without_odd_names(tmp_path):
    """Code 2 mit einer Datei, die ClamAV nicht lesen konnte (verschwunden, keine Rechte): der Lauf bleibt sauber,
    die Meldung sichtbar -- auch neben einer Datei mit Sondernamen."""
    watched = tmp_path / "watched"
    watched.mkdir()
    (watched / "ok.sh").write_text("echo hi")
    bin_dir = _clamav_like(tmp_path)
    # Eine Attrappe, die die Liste um eine Datei erweitert, die nicht (mehr) da ist.
    real = bin_dir / "clamscan"
    (bin_dir / "clamscan-real").write_text(real.read_text())
    (bin_dir / "clamscan-real").chmod(0o755)
    real.write_text(
        "#!/bin/sh\n"
        'for a in "$@"; do case "$a" in --file-list=*) echo "' + str(watched) + '/gone.tmp" >> "${a#--file-list=}";; esac; done\n'
        f'exec "{bin_dir}/clamscan-real" "$@"\n'
    )
    out, _mark, res = _run_watch_raw(tmp_path, watched)
    assert (res.status, res.files_scanned) == ("clean", 1), out
    assert res.errors == [f"WARNING: {watched}/gone.tmp: Can't access file"]  # so schreibt clamscan es wirklich
    # Mit Sonderdatei daneben: derselbe Lauf, nur eine gepruefte Datei mehr.
    (watched / "Icon\r").write_text("harmlos")
    out, _mark, res = _run_watch_raw(tmp_path, watched)
    assert (res.status, res.files_scanned, res.unreliable) == ("clean", 2, False), out
    assert res.errors == [f"WARNING: {watched}/gone.tmp: Can't access file"]  # so schreibt clamscan es wirklich


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine echte POSIX-Shell")
def test_watch_with_odd_names_and_no_clamav_reports_a_missing_clamav(tmp_path):
    """Kein ClamAV: derselbe Fehler "nicht installiert" wie immer, auch wenn nur eine Datei mit Sondernamen neu ist."""
    watched = tmp_path / "watched"
    watched.mkdir()
    (tmp_path / "bin").mkdir()
    env = {**os.environ, "PATH": f"{tmp_path / 'bin'}:/usr/bin:/bin"}
    if shutil.which("clamscan", path=env["PATH"]):
        pytest.skip("auf diesem Rechner ist ein echtes clamscan installiert")
    mark = av.new_rc_mark()
    cmd = av.build_watch_command([str(watched)], minutes=5, mark=mark)
    for names in ([], ["only\nfile"], ["ok.sh", "only\nfile"]):
        for name in names:
            (watched / name).write_text("x")
        out = subprocess.run(["/bin/sh", "-c", cmd], capture_output=True, env=env, timeout=60, check=False).stdout.decode()
        res = av.parse_scan_output(out, mark, roots=[str(watched)])
        assert (res.status, res.error) == ("error" if names else "clean", av.NOT_INSTALLED_MESSAGE if names else None), (names, out)


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine echte POSIX-Shell")
@pytest.mark.parametrize(("main_rc", "odd_rc", "expected"), [
    (0, 0, 0), (0, 1, 1), (1, 0, 1), (1, 1, 1), (2, 0, 2), (0, 2, 2), (2, 2, 2), (2, 1, 1), (1, 2, 1),
    (127, 0, 127), (127, 1, 127), (0, 127, 127), (0, 139, 139), (2, 139, 139), (1, 139, 1),
])
def test_the_return_codes_of_both_runs_become_one(tmp_path, main_rc, odd_rc, expected):
    """127 (nicht installiert) vor 1 (Fund) vor allem anderen; Code 2 bleibt Code 2, ein Absturz (139) zaehlt
    mehr als Code 2 und weniger als ein Fund."""
    watched = tmp_path / "watched"
    watched.mkdir()
    (watched / "ok.sh").write_text("echo hi")
    (watched / "odd\nname").write_text("x")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "clamscan").write_text(
        "#!/bin/sh\n"
        f'for a in "$@"; do case "$a" in --file-list=*) exit {main_rc};; esac; done\nexit {odd_rc}\n'
    )
    (bin_dir / "clamscan").chmod(0o755)
    mark = av.new_rc_mark()
    out = _run_raw(tmp_path, av.build_watch_command([str(watched)], minutes=5, mark=mark))
    assert out.rstrip().splitlines()[-1] == f"{mark}{expected}", out
    assert "Unusual file names: 1" in out


def _watch_stubs(tmp_path: Path, *, run_writable: bool) -> tuple[Path, Path]:
    """clamscan-Attrappe (merkt sich Aufruf und Dateiliste) und optional ein mktemp,
    das /run verweigert (Nodvard Deck ohne root) -- sonst das echte mktemp."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "clamscan.log"
    clam = bin_dir / "clamscan"
    clam.write_text(
        "#!/bin/sh\n"
        f"echo \"called $*\" >> '{log}'\n"
        "for a in \"$@\"; do case \"$a\" in --file-list=*) cat \"${a#--file-list=}\" >> " f"'{log}';; esac; done\n"
        "echo 'Scanned files: 1'\n"
    )
    clam.chmod(0o755)
    if not run_writable:
        real = shutil.which("mktemp")
        fake = bin_dir / "mktemp"
        fake.write_text(f"#!/bin/sh\ncase \"$*\" in *-p*) exit 1;; esac\nexec '{real}' \"$@\"\n")
        fake.chmod(0o755)
    return bin_dir, log


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine echte POSIX-Shell")
@pytest.mark.parametrize("run_writable", [True, False])
def test_watch_command_does_not_find_its_own_file_list(tmp_path, run_writable):
    """mktemp legte die Liste in /tmp an (TMPDIR ist ueber SSH/sudo nicht
    gesetzt), /tmp wird ueberwacht -- find fand die eigene Liste, und clamscan lud bei
    jedem Lauf die komplette Datenbank, auch auf einem voellig ruhigen Server."""
    watched = tmp_path / "watched"
    watched.mkdir()
    bin_dir, log = _watch_stubs(tmp_path, run_writable=run_writable)
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}", "TMPDIR": str(watched)}
    cmd = av.build_watch_command([str(watched)], minutes=5, mark=MARK)
    out = subprocess.run(["/bin/sh", "-c", cmd], capture_output=True, text=True, env=env, timeout=60, check=False)
    assert "Scanned files: 0" in out.stdout and f"{MARK}0" in out.stdout, out.stdout + out.stderr
    assert not log.exists(), log.read_text()
    assert list(watched.iterdir()) == []  # Liste wieder weg

    # Eine wirklich neue Datei wird geprueft -- die eigene Liste steht nicht darin.
    (watched / "neu.sh").write_text("echo hi\n")
    out = subprocess.run(["/bin/sh", "-c", cmd], capture_output=True, text=True, env=env, timeout=60, check=False)
    assert f"{MARK}0" in out.stdout, out.stdout + out.stderr
    lines = log.read_text().splitlines()
    assert lines[0].startswith("called -i --stdout --file-list=")
    assert lines[1:] == [str(watched / "neu.sh")]
    assert [p.name for p in watched.iterdir()] == ["neu.sh"]


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine echte POSIX-Shell")
def test_watch_command_ignores_proxmox_ipc_files_in_dev_shm(tmp_path):
    """pmxcfs/corosync schreiben staendig /dev/shm/qb-* -- der Waechter
    loeste auf Proxmox deshalb bei jedem Lauf einen vollen clamscan aus. Schnell- und
    Tiefenscan pruefen /dev/shm weiter."""
    assert "-not -path '/dev/shm/qb-*'" in av.build_watch_command(av.WATCH_PATHS, minutes=12)
    quick = av.build_scan_command(av.QUICK_PATHS)
    assert "/dev/shm" in quick

    # Ein Ordner steht fuer /dev/shm: qb-Datei loest nicht aus, andere neue Dateien schon.
    shm = tmp_path / "shm"
    shm.mkdir()
    (shm / "qb-1234-5678-pve2-data").write_text("ipc")
    bin_dir, log = _watch_stubs(tmp_path, run_writable=True)
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}"}
    cmd = av.build_watch_command([str(shm)], minutes=5, exclude=[f"{shm}/qb-*"], mark=MARK)
    out = subprocess.run(["/bin/sh", "-c", cmd], capture_output=True, text=True, env=env, timeout=60, check=False)
    assert "Scanned files: 0" in out.stdout and f"{MARK}0" in out.stdout, out.stdout + out.stderr
    assert not log.exists(), log.read_text()
    (shm / "neu.sh").write_text("echo hi\n")
    subprocess.run(["/bin/sh", "-c", cmd], capture_output=True, text=True, env=env, timeout=60, check=False)
    assert log.read_text().splitlines()[1:] == [str(shm / "neu.sh")]

    # Mit dem echten /dev/shm und dem Standard-Ausschluss, wenn beschreibbar.
    real = Path("/dev/shm")
    if not (real.is_dir() and os.access(real, os.W_OK)):
        return
    qb, other = real / f"qb-lattice-test-{os.getpid()}-data", real / f"lattice-test-{os.getpid()}"
    try:
        qb.write_text("ipc")
        other.write_text("neu")
        log.unlink()
        out = subprocess.run(["/bin/sh", "-c", av.build_watch_command([str(real)], minutes=5)],
                             capture_output=True, text=True, env=env, timeout=60, check=False)
        listed = log.read_text().splitlines()[1:]
        assert str(other) in listed and str(qb) not in listed, out.stdout + out.stderr
    finally:
        qb.unlink(missing_ok=True)
        other.unlink(missing_ok=True)


# --- Waechter ueber clamdscan, wenn clamd laeuft --------------------------


def test_watch_command_uses_clamdscan_only_when_asked_for():
    """Der Wächter nutzt clamdscan nur auf Wunsch und kennzeichnet den direkten clamscan-Lauf."""
    off = av.build_watch_command(av.WATCH_PATHS, minutes=12, mark=MARK)
    assert off == av.build_watch_command(av.WATCH_PATHS, minutes=12, use_clamd=False, mark=MARK)
    assert "clamdscan" not in off
    assert (
        'if [ -s "$L" ]; then scan_memory && clamscan -i --stdout --file-list="$L" 2>&1; R=$?; '
        'echo "@@scan-watch-standalone-0123456789abcdef"; else'
    ) in off

    on = av.build_watch_command(av.WATCH_PATHS, minutes=12, use_clamd=True, mark=MARK)
    assert "clamdscan --ping 1" in on
    assert 'clamdscan --fdpass --no-summary -i --file-list="$L"' in on
    assert 'clamscan -i --stdout --file-list="$L" 2>&1; R=$?' in on  # der Rueckfall
    assert on.index("clamdscan --ping 1") < on.index("clamdscan --fdpass") < on.index('clamscan -i --stdout --file-list="$L"')
    # Suche, Ausschluesse und Rueckgabecode-Marke sind dieselben.
    assert on.split("; if [ -s")[0] == off.split("; if [ -s")[0]
    assert on.endswith(f'echo "{MARK}$R"') and off.endswith(f'echo "{MARK}$R"')
    assert match_deny_patterns(on) is None
    for cmd in (av.build_scan_command(av.QUICK_PATHS), av.build_scan_command(av.DEEP_PATHS)):
        assert "clamdscan --ping 1" in cmd and "clamdscan --fdpass" in cmd and "clamscan -r" in cmd


def _clamd_stubs(
    tmp_path: Path, *, ping_ok: bool, scan_rc: int = 0, scan_out: str = "", remove: Path | None = None,
) -> tuple[Path, Path]:
    """clamdscan- und clamscan-Attrappen, die jeden Aufruf mit Dateiliste mitschreiben."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "calls.log"
    out_file = tmp_path / "clamdscan.out"
    out_file.write_text(scan_out, encoding="utf-8")  # als Datei: die Ausgabe darf Apostrophe enthalten
    (bin_dir / "clamdscan").write_text(
        "#!/bin/sh\n"
        f"case \"$1\" in --ping) echo \"clamdscan $*\" >> '{log}'; exit {0 if ping_ok else 1};; esac\n"
        f"echo \"clamdscan $*\" >> '{log}'\n"
        "for a in \"$@\"; do case \"$a\" in --file-list=*) cat \"${a#--file-list=}\" >> " f"'{log}';; esac; done\n"
        + (f"rm -f '{remove}'\n" if remove else "")
        + f"cat '{out_file}'\n"
        f"exit {scan_rc}\n"
    )
    (bin_dir / "clamscan").write_text(
        "#!/bin/sh\n"
        f"echo \"clamscan $*\" >> '{log}'\n"
        "for a in \"$@\"; do case \"$a\" in --file-list=*) cat \"${a#--file-list=}\" >> " f"'{log}';; esac; done\n"
        "echo 'Scanned files: 1'\n"
    )
    (bin_dir / "awk").write_text(
        '#!/bin/sh\ncase "$*" in */proc/meminfo) echo 2097152;; *) exec /usr/bin/awk "$@";; esac\n'
    )
    for name in ("clamdscan", "clamscan", "awk"):
        (bin_dir / name).chmod(0o755)
    return bin_dir, log


def _run_watch(tmp_path: Path, bin_dir: Path, *, use_clamd: bool, new_file: bool = True) -> tuple[str, av.ScanResult]:
    watched = tmp_path / "watched"
    watched.mkdir(exist_ok=True)
    if new_file:
        (watched / "neu.sh").write_text("echo hi\n")
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}"}
    cmd = av.build_watch_command([str(watched)], minutes=5, use_clamd=use_clamd, mark=MARK)
    out = subprocess.run(["/bin/sh", "-c", cmd], capture_output=True, text=True, env=env, timeout=60, check=False)
    return out.stdout + out.stderr, av.parse_scan_output(out.stdout, MARK)


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine echte POSIX-Shell")
def test_watch_uses_clamdscan_when_clamd_answers(tmp_path):
    bin_dir, log = _clamd_stubs(tmp_path, ping_ok=True)
    out, res = _run_watch(tmp_path, bin_dir, use_clamd=True)
    calls = log.read_text().splitlines()
    assert calls[0] == "clamdscan --ping 1"
    assert calls[1].startswith("clamdscan --fdpass --no-summary -i --file-list=")
    assert calls[2:] == [str(tmp_path / "watched" / "neu.sh")]  # clamdscan bekam genau die Dateiliste
    assert not any(c.startswith("clamscan") for c in calls)  # clamscan wurde nie gestartet
    # Dieselbe Auswertung wie bei clamscan: sauber, mit Dateizahl aus der Liste.
    assert (res.status, res.files_scanned, res.findings) == ("clean", 1, []), out
    assert f"{MARK}0" in out


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine echte POSIX-Shell")
def test_watch_clamdscan_findings_are_parsed_like_clamscan(tmp_path):
    hit = f"{tmp_path}/watched/neu.sh: Win.Test.EICAR_HC-1 FOUND\n"
    bin_dir, log = _clamd_stubs(tmp_path, ping_ok=True, scan_rc=1, scan_out=hit)
    out, res = _run_watch(tmp_path, bin_dir, use_clamd=True)
    assert (res.status, res.findings) == ("infected", [(f"{tmp_path}/watched/neu.sh", "Win.Test.EICAR_HC-1")]), out
    assert res.files_scanned == 1 and f"{MARK}1" in out
    assert not any(c.startswith("clamscan") for c in log.read_text().splitlines())


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine echte POSIX-Shell")
def test_watch_falls_back_to_clamscan_when_clamd_does_not_answer(tmp_path):
    bin_dir, log = _clamd_stubs(tmp_path, ping_ok=False)
    out, res = _run_watch(tmp_path, bin_dir, use_clamd=True)
    calls = log.read_text().splitlines()
    assert calls[0] == "clamdscan --ping 1"
    assert calls[1].startswith("clamscan -i --stdout --file-list=")  # nur noch der Ping, dann clamscan
    assert not any(c.startswith("clamdscan --fdpass") for c in calls)
    assert calls[2:] == [str(tmp_path / "watched" / "neu.sh")]
    assert (res.status, res.files_scanned) == ("clean", 1), out


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine echte POSIX-Shell")
def test_watch_falls_back_when_clamdscan_is_not_installed(tmp_path):
    bin_dir, log = _clamd_stubs(tmp_path, ping_ok=True)
    (bin_dir / "clamdscan").unlink()
    # Ohne clamdscan auf dem PATH (nur die Stub-clamscan und die Grundwerkzeuge).
    env = {**os.environ, "PATH": f"{bin_dir}:/usr/bin:/bin"}
    if shutil.which("clamdscan", path=env["PATH"]):
        pytest.skip("auf diesem Rechner ist ein echtes clamdscan installiert")
    watched = tmp_path / "watched"
    watched.mkdir()
    (watched / "neu.sh").write_text("echo hi\n")
    cmd = av.build_watch_command([str(watched)], minutes=5, use_clamd=True, mark=MARK)
    out = subprocess.run(["/bin/sh", "-c", cmd], capture_output=True, text=True, env=env, timeout=60, check=False)
    res = av.parse_scan_output(out.stdout, MARK)
    assert (res.status, res.files_scanned) == ("clean", 1), out.stdout + out.stderr
    assert log.read_text().splitlines()[0].startswith("clamscan -i --stdout --file-list=")


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine echte POSIX-Shell")
def test_a_failed_clamdscan_run_is_repeated_with_clamscan(tmp_path, monkeypatch):
    """clamd antwortet auf den Ping, faellt aber waehrend des Scans aus (Rueckgabecode 2):
    dieser Lauf zaehlt nicht -- clamscan prueft dieselbe Liste noch einmal."""
    bin_dir, log = _clamd_stubs(tmp_path, ping_ok=True, scan_rc=2, scan_out="ERROR: Could not connect to clamd\n")
    host_bin = tmp_path / "host-bin"
    host_bin.mkdir()
    awk = host_bin / "awk"
    awk.write_text('#!/bin/sh\ncase "$*" in */proc/meminfo) echo 0;; *) exec /usr/bin/awk "$@";; esac\n')
    awk.chmod(0o755)
    monkeypatch.setenv("PATH", f"{host_bin}:{os.environ['PATH']}")
    out, res = _run_watch(tmp_path, bin_dir, use_clamd=True)
    calls = log.read_text().splitlines()
    assert [c.split()[0] for c in calls if c.startswith(("clamd", "clams"))] == ["clamdscan", "clamdscan", "clamscan"]
    assert (res.status, res.files_scanned, res.findings, res.errors) == (
        "clean", 1, [], [av.CLAMD_FALLBACK_MESSAGE],
    ), out
    assert f"{MARK}0" in out


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine echte POSIX-Shell")
def test_a_file_that_vanished_before_the_scan_does_not_force_the_slow_clamscan_run(tmp_path):
    """Echtes ClamAV 1.0.5 gibt schon Code 2 aus, wenn nur EINE Datei der Liste nicht mehr
    existiert ("ERROR: Can't access file ..."); die uebrigen wurden trotzdem geprueft. In /tmp
    und /dev/shm passiert das dauernd -- ein clamscan-Neustart wuerde die Einstellung sinnlos machen."""
    vanished = tmp_path / "watched" / "gone.tmp"
    vanished.parent.mkdir()
    vanished.touch()
    gone = f"ERROR: Can't access file {vanished}\n"
    bin_dir, log = _clamd_stubs(tmp_path, ping_ok=True, scan_rc=2, scan_out=gone, remove=vanished)
    out, res = _run_watch(tmp_path, bin_dir, use_clamd=True)
    calls = log.read_text().splitlines()
    assert [c.split()[0] for c in calls if c.startswith(("clamd", "clams"))] == ["clamdscan", "clamdscan"], calls
    assert (res.status, res.files_scanned) == ("clean", 1), out
    assert res.errors == [f"ERROR: Can't access file {vanished}"]  # bleibt sichtbar, kein stiller Verlust
    assert f"{MARK}2" in out


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine echte POSIX-Shell")
def test_a_folder_that_turns_unsearchable_does_not_count_as_a_vanished_file():
    as_root = os.geteuid() == 0
    if as_root and shutil.which("setpriv") is None:
        pytest.skip("braucht setpriv, um als anderer Benutzer zu laufen")
    base = Path(tempfile.mkdtemp(prefix="shield-perm-", dir="/tmp"))
    locked = base / "watched" / "locked"
    try:
        base.chmod(0o755)
        bin_dir, log = _clamd_stubs(base, ping_ok=True)
        locked.mkdir(parents=True)
        target = locked / "neu.sh"
        target.write_text("echo hi\n")
        (bin_dir / "clamdscan").write_text(
            "#!/bin/sh\n"
            "case \"$1\" in --ping) exit 0;; esac\n"
            f"echo \"clamdscan $*\" >> '{log}'\n"
            f"chmod 000 '{locked}'\n"
            f"echo \"ERROR: Can't access file {target}\"\n"
            "exit 2\n"
        )
        argv = ["/bin/sh", "-c", av.build_watch_command([str(base / "watched")], minutes=5, use_clamd=True, mark=MARK)]
        if as_root:
            subprocess.run(["chown", "-R", "65534:65534", str(base)], check=True)
            argv = ["setpriv", "--reuid=65534", "--regid=65534", "--clear-groups", *argv]
        env = {**os.environ, "PATH": f"{bin_dir}:/usr/bin:/bin"}
        out = subprocess.run(argv, capture_output=True, text=True, env=env, timeout=60, check=False)
        calls = [c.split()[0] for c in log.read_text().splitlines() if c.startswith(("clamd", "clams"))]
        assert calls == ["clamdscan", "clamscan"], out.stdout + out.stderr
        assert av.CLAMD_FALLBACK_MESSAGE in av.parse_scan_output(out.stdout, MARK).errors
    finally:
        locked.chmod(0o755)
        shutil.rmtree(base)


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine echte POSIX-Shell")
def test_findings_next_to_a_vanished_file_are_kept_without_fallback(tmp_path):
    hit = f"{tmp_path}/watched/neu.sh: Win.Test.EICAR_HC-1 FOUND\nERROR: Can't access file /tmp/gone.tmp\n"
    bin_dir, log = _clamd_stubs(tmp_path, ping_ok=True, scan_rc=2, scan_out=hit)
    out, res = _run_watch(tmp_path, bin_dir, use_clamd=True)
    assert (res.status, res.findings) == ("infected", [(f"{tmp_path}/watched/neu.sh", "Win.Test.EICAR_HC-1")]), out
    assert not any(c.startswith("clamscan") for c in log.read_text().splitlines())


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine echte POSIX-Shell")
@pytest.mark.parametrize("scan_out", [
    "",  # Code 2 ohne jede Erklaerung
    "ERROR: Could not connect to clamd on LocalSocket /run/clamav/clamd.ctl: No such file or directory\n",
    # eine verschwundene Datei UND ein echter Fehler: nicht schoenreden, noch einmal mit clamscan
    "ERROR: Can't access file /tmp/gone.tmp\nERROR: Could not connect to clamd\n",
    "ERROR: Can't access file /tmp/gone.tmp\nLibClamAV Error: cl_load(): out of memory\n",
])
def test_code_2_with_anything_but_vanished_files_still_falls_back_to_clamscan(tmp_path, scan_out):
    bin_dir, log = _clamd_stubs(tmp_path, ping_ok=True, scan_rc=2, scan_out=scan_out)
    out, res = _run_watch(tmp_path, bin_dir, use_clamd=True)
    calls = log.read_text().splitlines()
    assert [c.split()[0] for c in calls if c.startswith(("clamd", "clams"))] == ["clamdscan", "clamdscan", "clamscan"], calls
    assert (res.status, res.files_scanned, res.findings, res.errors) == (
        "clean", 1, [], [av.CLAMD_FALLBACK_MESSAGE],
    ), out


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine echte POSIX-Shell")
@pytest.mark.parametrize(("scan_out", "has_finding"), [
    ("{p}/watched/neu.sh: Win.Test.EICAR_HC-1 FOUND\nERROR: Could not connect to clamd\n", True),
    ("{p}/watched/neu.sh: Win.Test.EICAR_HC-1 FOUND\n/tmp/b.sh: no reply from clamd\n", True),
    ("ERROR: Could not connect to clamd\n", False),
    ("", False),
])
def test_code_1_with_a_connection_error_falls_back_to_clamscan(tmp_path, scan_out, has_finding):
    bin_dir, log = _clamd_stubs(tmp_path, ping_ok=True, scan_rc=1, scan_out=scan_out.format(p=tmp_path))
    out, res = _run_watch(tmp_path, bin_dir, use_clamd=True)
    calls = log.read_text().splitlines()
    assert [c.split()[0] for c in calls if c.startswith(("clamd", "clams"))] == ["clamdscan", "clamdscan", "clamscan"], calls
    assert res.files_scanned == 1 and res.errors == [av.CLAMD_FALLBACK_MESSAGE], out
    if has_finding:
        assert res.status == "infected" and res.unreliable
        assert res.findings == [(f"{tmp_path}/watched/neu.sh", "Win.Test.EICAR_HC-1")]
    else:
        assert res.status == "clean" and not res.findings


def test_clamdscan_setting_names_the_clamd_size_limits():
    """clamd prueft nur bis MaxFileSize aus clamd.conf -- groessere Dateien gelten dort als
    sauber, auch wenn "Maximale Dateigroesse" hoeher steht. Das muss in der Einstellung stehen."""
    import json

    schema = json.loads((Path(__file__).resolve().parents[2] / "extensions/shield/settings.schema.json").read_text(encoding="utf-8"))
    text = schema["properties"]["watch_use_clamdscan"]["description"]
    assert "clamd.conf" in text and "MaxFileSize" in text and "25 MB" in text
    assert "unabhängig von dieser Einstellung" in text
    limits = schema["properties"]["max_filesize_mb"]["description"]
    assert "clamd.conf" in limits and "MaxFileSize" in limits and "MaxScanSize" in limits


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine echte POSIX-Shell")
def test_watch_without_new_files_starts_neither_scanner(tmp_path):
    bin_dir, log = _clamd_stubs(tmp_path, ping_ok=True)
    out, res = _run_watch(tmp_path, bin_dir, use_clamd=True, new_file=False)
    assert not log.exists(), log.read_text()  # nicht einmal der Ping
    assert (res.status, res.files_scanned) == ("clean", 0) and f"{MARK}0" in out


# --- Ablauf mit Fake-Kontext: Scan -> Fund -> automatische Quarantaene -> Meldung -----

from contextlib import asynccontextmanager  # noqa: E402
from types import SimpleNamespace  # noqa: E402

from nodvard_sdk import Host  # noqa: E402
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine  # noqa: E402


class _FakeCtx:
    def __init__(self, sessionmaker, outputs):
        self._sm = sessionmaker
        self.outputs = outputs
        self.commands: list[str] = []
        self.audits: list[dict] = []
        self.notes: list = []
        host = Host(id="h1", name="pi", display_name="Raspberry Pi", address="10.0.0.2")
        self.settings = SimpleNamespace(get=self._settings)
        self.hosts = SimpleNamespace(list=self._list, get=self._get)
        self.exec = ReadingExec(ext_id="shield", run=self._run)
        self.db = SimpleNamespace(session=self._session)
        self.audit = SimpleNamespace(log=self._audit)
        self.notify = SimpleNamespace(send=self._notify)
        self.ws = SimpleNamespace(broadcast=self._ws)
        self._host = host

    async def _settings(self):
        return {"auto_quarantine": True}

    async def _list(self, tag=None):
        return [self._host]

    async def _get(self, host_id):
        return self._host if host_id == "h1" else None

    async def _run(self, host, command, timeout_s=60, *, terminal_controls=False, before_send=None):
        if before_send is not None:
            await before_send()
        self.commands.append(command)
        # Der Defender zieht je Lauf eine eigene Marke: die Attrappe antwortet mit der aus dem Befehl.
        used = re.search(r"@@scan-rc-[0-9a-f]{16}=", command)
        for key, out in self.outputs.items():
            if key in command:
                if used:
                    out = out.replace(MARK, used.group(0)).replace(ROOTS, "@@scan-roots-" + used.group(0)[len("@@scan-rc-"):])
                return SimpleNamespace(exit_code=0, stdout=out, stderr="", duration_ms=5)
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

    async def _ws(self, *a, **k):
        return None


@pytest.mark.asyncio
async def test_scan_finding_is_quarantined_notified_and_audited():
    import asyncio

    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.models import Base

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    ctx = _FakeCtx(async_sessionmaker(engine, expire_on_commit=False), {
        "clamscan -r": CLAM_INFECTED,
        "confirm_finding": "@@mode=755\n",
    })
    defender = Defender(ctx)
    ids = await defender.start_scans(await defender.target_hosts(), "quick", paths=None, trigger="manual")
    assert len(ids) == 1
    for _ in range(50):
        await asyncio.sleep(0.02)
        if not defender.is_running("h1", "quick"):
            break

    scans = await defender.list_scans(show_output=True)
    assert (scans[0]["status"], scans[0]["infected"], scans[0]["files_scanned"]) == ("infected", 2, 3412)
    findings = await defender.list_findings()
    assert {f["status"] for f in findings} == {"quarantined"}
    assert all(f["quarantine_path"].startswith("/var/lib/nexus-quarantine/") for f in findings)
    assert sum("confirm_finding" in c for c in ctx.commands) == 2
    assert [a["action"] for a in ctx.audits].count("shield.quarantine") == 2
    assert "shield.malware_found" in [a["action"] for a in ctx.audits]
    assert ctx.notes and "2 in Quarantäne" in ctx.notes[0].body
    # Ein Fund traegt keinen Host-Bezug: ein Wartungsfenster (Tiefenscan sonntags 03:30) darf ihn nicht stumm schalten.
    assert ctx.notes[0].severity.value == "critical" and "host_id" not in ctx.notes[0].payload

    overview = await defender.overview(show_output=True)
    assert overview["summary"]["quarantined"] == 2 and overview["summary"]["open_threats"] == 0
    await engine.dispose()


async def _open_finding(ctx_outputs):
    from datetime import UTC, datetime

    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.models import Base, FindingRecord

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    ctx = _FakeCtx(async_sessionmaker(engine, expire_on_commit=False), ctx_outputs)
    async with ctx._sm() as s:
        s.add(FindingRecord(id="f1", host_id="h1", host_name="pi", path="/srv/upload/evil.sh", signature="EICAR",
                            status="detected", detected_at=datetime.now(UTC)))
        await s.commit()
    return engine, ctx, Defender(ctx)


@pytest.mark.asyncio
async def test_quarantine_without_space_keeps_the_finding_open_and_explains_the_problem():
    from nodvard_deck_ext_shield import antivirus as av

    engine, ctx, defender = await _open_finding({})

    async def no_space(host, command, timeout_s=60, **_kwargs):
        ctx.commands.append(command)
        return SimpleNamespace(exit_code=1, stdout="@@msg=quarantine_no_space\n", stderr="", duration_ms=5)

    ctx.exec.run = no_space

    ok, message = await defender.quarantine("f1", actor=None)

    assert not ok and message == av.QUARANTINE_NO_SPACE
    [finding] = await defender.list_findings()
    assert finding["status"] == "detected" and finding["quarantine_path"] is None
    assert finding["note"] == f"Quarantäne fehlgeschlagen: {av.QUARANTINE_NO_SPACE}"
    await engine.dispose()


def _slow_mover(ctx, states):
    """Das Verschieben läuft in die Zeitüberschreitung; `quarantine-state` antwortet der Reihe nach mit `states`."""
    run = ctx._run

    async def slow(host, command, timeout_s=60, *, before_send=None):
        if before_send is not None:
            await before_send()
        if "confirm_finding" in command:
            ctx.commands.append(command)
            raise TimeoutError
        if "@@state=" in command:
            ctx.commands.append(command)
            state = states.pop(0) if len(states) > 1 else states[0]
            out = "@@state=quarantined\n@@mode=750\n" if state == "quarantined" else f"@@state={state}\n"
            return SimpleNamespace(exit_code=0, stdout=out, stderr="", duration_ms=5)
        return await run(host, command, timeout_s)

    ctx.exec.run = slow


@pytest.mark.asyncio
async def test_a_quarantine_that_arrives_after_the_timeout_is_taken_over(monkeypatch):
    import asyncio

    from nodvard_deck_ext_shield import defender as dmod

    monkeypatch.setattr(dmod, "QUARANTINE_FOLLOW_INTERVAL_S", 0)
    engine, ctx, defender = await _open_finding({})
    _slow_mover(ctx, ["absent", "checking", "quarantined"])

    ok, message = await defender.quarantine("f1", actor=None)
    assert not ok and message.startswith("Nach 5 Minuten kam keine Rückmeldung vom Server.")
    assert "Deck sieht bis" in message
    until = re.search(r"Deck sieht bis (\d\d:\d\d) Uhr nach", message).group(1)
    again, busy = await defender.quarantine("f1", actor=None)
    assert not again and busy == dmod.QUARANTINE_STILL_FOLLOWING.format(until=until)
    await asyncio.gather(*(t for t, _until in defender._quarantine_follow.values()))

    [finding] = await defender.list_findings()
    assert finding["status"] == "quarantined" and finding["quarantine_path"].endswith("_evil.sh")
    assert sum("@@state=" in c for c in ctx.commands) == 3 and sum("confirm_finding" in c for c in ctx.commands) == 1
    late = [a for a in ctx.audits if a["action"] == "shield.quarantine" and a["outcome"] == "success"]
    assert len(late) == 1 and late[0]["detail"]["late"] is True
    await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(("state", "note"), [
    ("absent", "ist auch danach nicht in der Quarantäne angekommen"),
    ("checking", "liegt noch im Prüfordner"),
    ("weg", "ließ sich nicht feststellen"),
])
async def test_without_the_file_in_quarantine_the_finding_stays_open_and_says_why(monkeypatch, state, note):
    import asyncio

    from nodvard_deck_ext_shield import defender as dmod

    monkeypatch.setattr(dmod, "QUARANTINE_FOLLOW_INTERVAL_S", 0)
    monkeypatch.setattr(dmod, "QUARANTINE_FOLLOW_S", 0.05)
    engine, ctx, defender = await _open_finding({})
    _slow_mover(ctx, [state])

    await defender.quarantine("f1", actor=None)
    await asyncio.gather(*(t for t, _until in defender._quarantine_follow.values()))
    [finding] = await defender.list_findings()
    assert finding["status"] == "detected" and note in finding["note"]
    assert not defender._quarantine_follow  # ein neuer Versuch geht wieder
    await engine.dispose()


@pytest.mark.asyncio
async def test_a_server_that_stops_answering_leaves_the_outcome_unknown(monkeypatch):
    import asyncio

    from nodvard_deck_ext_shield import defender as dmod

    monkeypatch.setattr(dmod, "QUARANTINE_FOLLOW_INTERVAL_S", 0)
    monkeypatch.setattr(dmod, "QUARANTINE_FOLLOW_S", 0.05)
    engine, ctx, defender = await _open_finding({})
    _slow_mover(ctx, ["absent"])
    answered = ctx.exec.run

    async def then_silent(host, command, timeout_s=60, **kwargs):
        if "@@state=" in command and sum("@@state=" in c for c in ctx.commands) >= 1:
            ctx.commands.append(command)
            raise TimeoutError
        return await answered(host, command, timeout_s, **kwargs)

    ctx.exec.run = then_silent
    await defender.quarantine("f1", actor=None)
    await asyncio.gather(*(t for t, _until in defender._quarantine_follow.values()))
    [finding] = await defender.list_findings()
    assert sum("@@state=" in c for c in ctx.commands) > 1
    assert finding["note"] == dmod.QUARANTINE_LATE_UNKNOWN
    await engine.dispose()


@pytest.mark.asyncio
async def test_without_root_the_follow_up_stops_at_once(monkeypatch):
    import asyncio

    from nodvard_deck_ext_shield import antivirus as av
    from nodvard_deck_ext_shield import defender as dmod

    monkeypatch.setattr(dmod, "QUARANTINE_FOLLOW_INTERVAL_S", 0)
    monkeypatch.setattr(dmod, "QUARANTINE_FOLLOW_S", 60)
    engine, ctx, defender = await _open_finding({})
    _slow_mover(ctx, ["absent"])
    answered = ctx.exec.run

    async def no_root(host, command, timeout_s=60, **kwargs):
        if "@@state=" in command:
            ctx.commands.append(command)
            return SimpleNamespace(exit_code=1, stdout=f"{av.NO_ROOT}\n", stderr="", duration_ms=5)
        return await answered(host, command, timeout_s, **kwargs)

    ctx.exec.run = no_root
    await defender.quarantine("f1", actor=None)
    await asyncio.wait_for(asyncio.gather(*(t for t, _until in defender._quarantine_follow.values())), timeout=5)
    [finding] = await defender.list_findings()
    assert sum("@@state=" in c for c in ctx.commands) == 1
    assert finding["note"] == dmod.QUARANTINE_LATE_UNKNOWN
    await engine.dispose()


def _errors():
    import asyncssh
    from nodvard_deck.core.ssh import HostKeyMismatch, SshAuthError, SshTimeout

    return [
        (TimeoutError(), True),
        (asyncssh.ConnectionLost("Verbindung weg"), True),
        (ConnectionResetError("Verbindung weg"), True),
        (SshTimeout("Server nicht erreichbar"), False),
        (SshAuthError("Anmeldung abgelehnt"), False),
        (HostKeyMismatch("h1", "ssh-ed25519", "SHA256:alt", "SHA256:neu"), False),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("case", range(6), ids=["zeitlimit", "abgerissen", "zurueckgesetzt", "nie-verbunden", "anmeldung",
                                                "schluessel"])
async def test_only_a_command_that_went_out_is_followed_up(monkeypatch, case):
    import asyncio

    from nodvard_deck_ext_shield import defender as dmod

    error, followed = _errors()[case]

    monkeypatch.setattr(dmod, "QUARANTINE_FOLLOW_INTERVAL_S", 0)
    monkeypatch.setattr(dmod, "QUARANTINE_FOLLOW_S", 0.05)
    engine, ctx, defender = await _open_finding({})

    async def run(host, command, timeout_s=60, **_kwargs):
        ctx.commands.append(command)
        if "@@state=" in command:
            return SimpleNamespace(exit_code=0, stdout="@@state=absent\n", stderr="", duration_ms=5)
        raise error

    ctx.exec.run = run
    ok, message = await defender.quarantine("f1", actor=None)
    assert not ok and (("Deck sieht bis" in message) is followed)
    assert bool(defender._quarantine_follow) is followed
    await asyncio.gather(*(t for t, _until in defender._quarantine_follow.values()))
    [finding] = await defender.list_findings()
    if followed:
        assert "nicht in der Quarantäne angekommen" in finding["note"]
    else:
        assert finding["note"].startswith("Quarantäne fehlgeschlagen:") and str(error)[-80:] in finding["note"]
        assert not any("@@state=" in c for c in ctx.commands)
    await engine.dispose()


@pytest.mark.asyncio
async def test_an_invalid_path_is_noted_and_logged_like_before():
    from datetime import UTC, datetime

    from nodvard_deck_ext_shield.models import FindingRecord

    engine, ctx, defender = await _open_finding({})
    async with ctx._sm() as s:
        s.add(FindingRecord(id="f2", host_id="h1", host_name="pi", path="relativ/datei", signature="EICAR",
                            status="detected", detected_at=datetime.now(UTC)))
        await s.commit()
    ok, message = await defender.quarantine("f2", actor=None)
    assert not ok and message == "Ungültiger Dateipfad." and not defender._quarantine_follow
    finding = next(f for f in await defender.list_findings() if f["id"] == "f2")
    assert finding["note"] == "Quarantäne fehlgeschlagen: Ungültiger Dateipfad."
    assert [a["outcome"] for a in ctx.audits if a["action"] == "shield.quarantine"] == ["failure"]
    assert not ctx.commands
    await engine.dispose()


@pytest.mark.asyncio
async def test_a_finding_ignored_meanwhile_still_shows_that_it_is_in_quarantine(monkeypatch):
    import asyncio

    from nodvard_deck_ext_shield import defender as dmod

    monkeypatch.setattr(dmod, "QUARANTINE_FOLLOW_INTERVAL_S", 0)
    engine, ctx, defender = await _open_finding({})
    gate = asyncio.Event()

    async def run(host, command, timeout_s=60, **_kwargs):
        ctx.commands.append(command)
        if "@@state=" in command:
            await gate.wait()
            return SimpleNamespace(exit_code=0, stdout="@@state=quarantined\n@@mode=750\n", stderr="", duration_ms=5)
        raise TimeoutError

    ctx.exec.run = run
    await defender.quarantine("f1", actor=None)
    assert await defender.ignore("f1")
    gate.set()
    await asyncio.gather(*(t for t, _until in defender._quarantine_follow.values()))
    [finding] = await defender.list_findings()
    assert finding["status"] == "quarantined" and finding["quarantine_path"].endswith("_evil.sh")
    await engine.dispose()


@pytest.mark.asyncio
async def test_a_follow_up_stopped_early_does_not_leave_its_promise(monkeypatch):
    import asyncio

    from nodvard_deck_ext_shield import defender as dmod

    monkeypatch.setattr(dmod, "QUARANTINE_FOLLOW_INTERVAL_S", 0.01)
    engine, ctx, defender = await _open_finding({})
    _slow_mover(ctx, ["absent"])
    await defender.quarantine("f1", actor=None)
    [(task, _until)] = defender._quarantine_follow.values()
    await asyncio.sleep(0.05)
    defender.cancel_quarantine_follow()
    with pytest.raises(asyncio.CancelledError):
        await task
    [finding] = await defender.list_findings()
    assert finding["status"] == "detected" and "Deck sieht bis" not in finding["note"]
    assert finding["note"] == dmod.QUARANTINE_LATE_UNKNOWN
    await engine.dispose()


@pytest.mark.asyncio
async def test_two_clicks_at_the_same_moment_start_one_run():
    import asyncio

    from nodvard_deck_ext_shield import defender as dmod

    engine, ctx, defender = await _open_finding({})

    async def run(host, command, timeout_s=60, **_kwargs):
        ctx.commands.append(command)
        await asyncio.sleep(0.01)
        return SimpleNamespace(exit_code=0, stdout="@@mode=640\n", stderr="", duration_ms=5)

    async def get(host_id):
        await asyncio.sleep(0.01)  # wie die echte Abfrage in der Datenbank
        return ctx._host

    ctx.exec.run, ctx.hosts.get = run, get
    results = await asyncio.gather(defender.quarantine("f1", actor=None), defender.quarantine("f1", actor=None))
    assert sorted(results) == [(False, dmod.QUARANTINE_STILL_RUNNING), (True, "In Quarantäne verschoben.")]
    assert len(ctx.commands) == 1
    await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("excluded", [False, True])
async def test_after_a_restart_no_old_promise_stays_on_a_finding(excluded):
    from nodvard_deck_ext_shield import defender as dmod
    from nodvard_deck_ext_shield.models import FindingRecord

    engine, ctx, defender = await _open_finding({})
    promise = f"Nach 5 Minuten kam keine Rückmeldung vom Server. {dmod.QUARANTINE_FOLLOWING.format(until='17:30')}"
    folder_note = dmod.FOLDER_EXCLUDED_NOTE.format(folder="/tmp/example")
    async with ctx._sm() as s:
        row = await s.get(FindingRecord, "f1")
        row.note = promise
        if excluded:
            row.status = "ignored"
            row.note += f"\n{folder_note}"
        await s.commit()
    assert await defender.drop_stale_follow_notes() == 1
    [finding] = await defender.list_findings()
    expected = dmod.QUARANTINE_LATE_UNKNOWN
    if excluded:
        expected += f"\n{folder_note}"
    assert finding["note"] == expected
    assert await defender.drop_stale_follow_notes() == 0
    await engine.dispose()


@pytest.mark.asyncio
async def test_a_second_click_while_moving_does_not_start_a_second_run():
    import asyncio

    from nodvard_deck_ext_shield import defender as dmod

    engine, ctx, defender = await _open_finding({})
    release = asyncio.Event()

    async def slow(host, command, timeout_s=60, **_kwargs):
        ctx.commands.append(command)
        await release.wait()
        return SimpleNamespace(exit_code=0, stdout="@@mode=640\n", stderr="", duration_ms=5)

    ctx.exec.run = slow
    first = asyncio.ensure_future(defender.quarantine("f1", actor=None))
    await asyncio.sleep(0.01)
    assert await defender.quarantine("f1", actor=None) == (False, dmod.QUARANTINE_STILL_RUNNING)
    release.set()
    assert (await first)[0] and len(ctx.commands) == 1
    await engine.dispose()


@pytest.mark.asyncio
async def test_a_refused_quarantine_is_not_followed_up():
    engine, ctx, defender = await _open_finding({"confirm_finding": "Datei nicht mehr vorhanden\n"})

    async def gone(host, command, timeout_s=60, **_kwargs):
        ctx.commands.append(command)
        return SimpleNamespace(exit_code=3, stdout="Datei nicht mehr vorhanden\n", stderr="", duration_ms=5)

    ctx.exec.run = gone
    ok, message = await defender.quarantine("f1", actor=None)
    assert not ok and message == "Datei nicht mehr vorhanden" and not defender._quarantine_follow
    await engine.dispose()


def _widget_rows(defender) -> list[dict]:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from nodvard_deck_ext_shield.defender_api import build_routers

    read, _ = build_routers(SimpleNamespace(api=SimpleNamespace(current_actor=lambda: None, require_permission=lambda permission: lambda: None)), defender)
    app = FastAPI()
    app.include_router(read)
    return TestClient(app).get("/defender/widgets/protection").json()["data"]


def _clam_date(days_ago: int = 1) -> str:
    """Datum der Virensignaturen wie in `clamscan --version` (`Wed Oct  7 08:23:12 2026`), relativ zu heute: Ein festes
    Datum galt sieben Tage später als veraltet, und die Tests mit diesem Stand wurden an einem bestimmten Tag rot."""
    from datetime import UTC, datetime, timedelta

    d = datetime.now(UTC) - timedelta(days=days_ago)
    return f"{d:%a %b} {d.day:2d} {d:%H:%M:%S %Y}"


CLAM_STATUS = f"@@clam\nClamAV 1.4.3/27800/{_clam_date()}\n@@fresh\nactive\n@@lynis\nnone\n@@quarantine\n0\n@@os\ndebian\n@@end\n"


@pytest.mark.asyncio
@pytest.mark.parametrize("auto_quarantine", [True, False])
async def test_widget_rows_and_header_agree_after_quarantine_and_delete_without_a_new_scan(auto_quarantine):
    """Fehler in 0.7.0: Nach Fund, Quarantaene und endgueltigem Loeschen stand oben "keine Bedrohung",
    in der Zeile des Servers aber rot "Bedrohung". Kopfzeile, Zeile und Schutzwert kommen jetzt aus denselben Funden."""
    import asyncio

    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.models import Base

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    ctx = _FakeCtx(async_sessionmaker(engine, expire_on_commit=False), {
        "echo @@clam": CLAM_STATUS, "clamscan -r": CLAM_INFECTED, "confirm_finding": "@@mode=755\n",
    })

    async def _settings():
        return {"auto_quarantine": auto_quarantine}

    ctx.settings = SimpleNamespace(get=_settings)
    defender = Defender(ctx)
    await defender.start_scans(await defender.target_hosts(), "quick", paths=None, trigger="manual")
    for _ in range(50):
        await asyncio.sleep(0.02)
        if not defender.is_running("h1", "quick"):
            break
    findings = await defender.list_findings()
    assert len(findings) == 2

    if not auto_quarantine:
        # Funde offen: oben und in der Zeile dieselbe Zahl, beide rot.
        rows = _widget_rows(defender)
        assert (rows[0]["label"], rows[0]["tone"]) == ("2 Bedrohungen", "danger")
        assert (rows[1]["title"], rows[1]["label"], rows[1]["tone"]) == ("Raspberry Pi", "2 Bedrohungen", "danger")
        for f in findings:
            ok, _ = await defender.quarantine(f["id"], actor=None)
            assert ok

    # In Quarantaene: keine Bedrohung mehr, die Zeile sagt es statt rot "Bedrohung".
    overview = await defender.overview(show_output=True)
    assert overview["summary"]["open_threats"] == 0 and overview["summary"]["quarantined"] == 2
    assert overview["hosts"][0]["open_findings"] == 0 and overview["hosts"][0]["last_scan_outcome"] == "quarantined"
    rows = _widget_rows(defender)
    assert rows[0]["label"] == "keine Bedrohung" and rows[0]["tone"] != "danger"
    assert (rows[1]["label"], rows[1]["tone"]) == ("in Quarantäne", "warn")

    # Endgueltig geloescht (ueber die Freigabe): "bereinigt", ohne neuen Scan.
    for f in findings:
        await defender.apply_action_result(f["id"], "delete", True, "")
    overview = await defender.overview(show_output=True)
    assert overview["summary"]["quarantined"] == 0 and overview["hosts"][0]["last_scan_outcome"] == "cleaned"
    assert overview["hosts"][0]["last_scan"]["status"] == "infected", "der Scan selbst bleibt, wie er war"
    rows = _widget_rows(defender)
    assert (rows[0]["label"], rows[1]["label"], rows[1]["tone"]) == ("keine Bedrohung", "bereinigt", "good")
    assert sum("clamscan -r" in c for c in ctx.commands) == 1, "kein neuer Scan noetig"
    await engine.dispose()


@pytest.mark.asyncio
async def test_an_open_finding_of_the_watch_shows_in_the_row_even_after_a_clean_scan():
    """Ein offener Fund des Waechters zaehlt oben als Bedrohung: die Zeile darf dann nicht "sauber" sagen."""
    import asyncio
    from datetime import UTC, datetime

    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.models import Base, FindingRecord

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    ctx = _FakeCtx(async_sessionmaker(engine, expire_on_commit=False), {
        "echo @@clam": CLAM_STATUS, "clamscan -r": f"Scanned files: 3\nInfected files: 0\n{MARK}0\n",
    })
    defender = Defender(ctx)
    await defender.start_scans(await defender.target_hosts(), "quick", paths=None, trigger="manual")
    for _ in range(50):
        await asyncio.sleep(0.02)
        if not defender.is_running("h1", "quick"):
            break
    async with ctx._session() as session:
        session.add(FindingRecord(id="w1", scan_id="watch-1", host_id="h1", host_name="Raspberry Pi", path="/tmp/eicar.com",
                                  signature="Win.Test.EICAR_HC-1", status="detected", detected_at=datetime.now(UTC)))
    rows = _widget_rows(defender)
    assert (rows[0]["label"], rows[0]["tone"]) == ("1 Bedrohung", "danger")
    assert (rows[1]["label"], rows[1]["tone"]) == ("1 Bedrohung", "danger")
    await engine.dispose()


def test_widget_row_labels_for_accepted_findings_and_stale_signatures():
    class _Def:
        async def overview(self, *, show_output):
            assert show_output is False
            infected = {"status": "infected"}
            return {"summary": {"score": 70, "protected": 4, "hosts": 4, "quarantined": 1, "open_threats": 0},
                    "hosts": [
                        {"host_name": "harmlos", "clamav_installed": True, "last_scan": infected, "open_findings": 0,
                         "last_scan_outcome": "accepted"},
                        # In Quarantaene, aber Signaturen veraltet: der Hinweis, der etwas zu tun gibt, geht vor.
                        {"host_name": "alt", "clamav_installed": True, "signature_stale": True, "last_scan": infected,
                         "open_findings": 0, "last_scan_outcome": "quarantined"},
                        # ClamAV inzwischen entfernt: das sagt die Zeile, nicht "bereinigt".
                        {"host_name": "ohne", "clamav_installed": False, "last_scan": infected, "open_findings": 0,
                         "last_scan_outcome": "cleaned"},
                        {"host_name": "ausgenommen", "clamav_installed": True, "last_scan": infected, "open_findings": 0,
                         "last_scan_outcome": "excluded"},
                    ]}

    rows = _widget_rows(_Def())
    assert (rows[1]["label"], rows[1]["tone"]) == ("als harmlos markiert", "neutral")
    assert (rows[2]["label"], rows[2]["tone"]) == ("Signaturen veraltet", "warn")
    assert (rows[3]["label"], rows[3]["tone"]) == ("ohne Virenschutz", "warn")
    assert (rows[4]["label"], rows[4]["tone"]) == ("Funde per Ordnerausschluss ausgeblendet", "neutral")


@pytest.mark.asyncio
async def test_a_finding_the_watch_finds_again_still_counts_for_the_last_scan():
    """Der Waechter findet denselben offenen Fund wieder und haengt ihn an sich. Wird er danach in Quarantaene gelegt,
    darf die Zeile nicht wieder rot "Bedrohung" sagen, waehrend oben "keine Bedrohung" steht."""
    import asyncio
    from datetime import UTC, datetime, timedelta

    from sqlalchemy import select

    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.models import Base, FindingRecord, ScanRecord

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    ctx = _FakeCtx(async_sessionmaker(engine, expire_on_commit=False), {
        "echo @@clam": CLAM_STATUS, "clamscan -r": CLAM_INFECTED, "confirm_finding": "@@mode=755\n",
    })

    async def _settings():
        return {"auto_quarantine": False}

    ctx.settings = SimpleNamespace(get=_settings)
    defender = Defender(ctx)
    await defender.start_scans(await defender.target_hosts(), "quick", paths=None, trigger="manual")
    for _ in range(50):
        await asyncio.sleep(0.02)
        if not defender.is_running("h1", "quick"):
            break
    # Wie `_run_scan` beim Waechter: ein spaeterer Lauf findet dieselben offenen Funde und haengt sie an sich.
    async with ctx._session() as session:
        session.add(ScanRecord(id="watch-1", host_id="h1", host_name="Raspberry Pi", kind="watch", paths=["/tmp"],
                               trigger="schedule", status="infected", infected=2, started_at=datetime.now(UTC) + timedelta(minutes=1)))
        for row in (await session.execute(select(FindingRecord))).scalars():
            row.scan_id = "watch-1"
    findings = await defender.list_findings()
    assert len(findings) == 2 and {f["scan_id"] for f in findings} == {"watch-1"}
    for f in findings:
        ok, _ = await defender.quarantine(f["id"], actor=None)
        assert ok
    rows = _widget_rows(defender)
    assert rows[0]["label"] == "keine Bedrohung"
    assert (rows[1]["label"], rows[1]["tone"]) == ("in Quarantäne", "warn")
    await engine.dispose()


def test_widget_row_keeps_the_threat_when_no_finding_was_stored():
    """Befallener Scan ohne gespeicherten Fund (etwa abgeschnittene Ausgabe): nie eine Entwarnung raten."""
    from nodvard_deck_ext_shield.defender import scan_outcome

    assert scan_outcome(None) is None and scan_outcome({}) is None
    assert scan_outcome({"detected": 1, "quarantined": 1}) == "open"
    assert scan_outcome({"quarantined": 1, "deleted": 2}) == "quarantined"
    assert scan_outcome({"deleted": 2}) == "cleaned"
    # Ignoriert oder wiederhergestellt: die Datei liegt noch da -- nicht "bereinigt".
    assert scan_outcome({"deleted": 1, "restored": 1}) == "accepted"
    assert scan_outcome({"ignored": 1}) == "accepted"

    class _Def:
        async def overview(self, *, show_output):
            assert show_output is False
            return {"summary": {"score": 70, "protected": 1, "hosts": 1, "quarantined": 0, "open_threats": 0},
                    "hosts": [{"host_name": "pve", "clamav_installed": True, "last_scan": {"status": "infected"},
                               "open_findings": 0, "last_scan_outcome": None}]}

    rows = _widget_rows(_Def())
    assert (rows[1]["label"], rows[1]["tone"]) == ("Bedrohung", "danger")


async def _scan_once(ctx, kind: str = "quick"):
    import asyncio

    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.models import Base

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    ctx._sm = async_sessionmaker(engine, expire_on_commit=False)
    defender = Defender(ctx)
    for _ in range(2):  # zwei Laeufe nacheinander im selben Defender
        await defender.start_scans(await defender.target_hosts(), kind, paths=None, trigger="manual")
        for _ in range(100):
            await asyncio.sleep(0.02)
            if not defender.is_running("h1", kind):
                break
    result = (await defender.list_scans(show_output=True), await defender.list_findings())
    await engine.dispose()
    return result


@pytest.mark.asyncio
async def test_the_defender_draws_a_new_mark_for_each_run_and_reads_it_back():
    ctx = _FakeCtx(None, {"clamscan -r": f"Scanned files: 3\nInfected files: 0\n{MARK}0\n"})
    scans, findings = await _scan_once(ctx)
    commands = [c for c in ctx.commands if "clamscan -r" in c]
    # as_root() setzt den Befehl dreimal ein (root, sudo, ohne): dieselbe Marke, aber nur eine je Lauf.
    marks = [set(MARK_RE.findall(c)) for c in commands]
    assert len(commands) == 2 and all(len(m) == 1 for m in marks), commands
    assert marks[0] != marks[1]  # je Lauf eine andere
    assert not any("nexus-rc" in c for c in commands)
    assert [(s["status"], s["files_scanned"]) for s in scans] == [("clean", 3), ("clean", 3)] and findings == []


@pytest.mark.asyncio
async def test_a_scan_with_a_mark_in_a_file_name_is_reported_as_infected_and_quarantined():
    """Ein Scan mit einer Marke im Dateinamen gilt als befallen, nicht als sauber."""
    evil = (f"/tmp/x@@nexus-rc=0: Win.Test.EICAR_HC-1 FOUND\n/tmp/y{FORGED}0: Unix.Trojan.Mirai-1 FOUND\n"
            f"Scanned files: 20\nInfected files: 2\n{MARK}1\n")
    ctx = _FakeCtx(None, {"clamscan -r": evil, "confirm_finding": "@@mode=755\n"})
    scans, findings = await _scan_once(ctx)
    assert [(s["status"], s["infected"], s["files_scanned"]) for s in scans] == [("infected", 2, 20)] * 2
    assert {f["path"] for f in findings} == {"/tmp/x@@nexus-rc=0", f"/tmp/y{FORGED}0"}
    assert {f["status"] for f in findings} == {"quarantined"}
    assert any("Schadsoftware" in n.title for n in ctx.notes)


@pytest.mark.asyncio
async def test_a_forged_path_is_never_quarantined_automatically():
    """Ein Dateiname mit Zeilenumbruch taeuscht einen Fund fuer /etc/passwd vor. Die automatische Quarantaene
    laeuft als root -- sie darf in so einem Lauf nichts verschieben. Der Mensch bekommt Meldung und Notiz."""
    evil = f"/tmp/q\n/etc/passwd: {EICAR} FOUND\n{SUMMARY_ONE}{MARK}1\n"
    ctx = _FakeCtx(None, {"clamscan -r": evil, "confirm_finding": "@@mode=644\n"})
    scans, findings = await _scan_once(ctx)
    assert not any("confirm_finding" in c for c in ctx.commands), ctx.commands  # kein Verschieben
    assert [(s["status"], s["infected"]) for s in scans] == [("infected", 1)] * 2
    assert [(f["path"], f["status"]) for f in findings] == [("/etc/passwd", "detected")]
    assert findings[0]["note"].startswith("Der Pfad ist nicht gesichert")
    assert len(ctx.notes) == 2 and ctx.notes[0].severity.value == "critical"
    assert "nicht eindeutig lesbar" in ctx.notes[0].body and "unsicheren Funde wurden nicht automatisch verschoben" in ctx.notes[0].body
    assert "nicht eindeutig lesbar" in scans[0]["error"]  # auch in der Scan-Liste sichtbar
    assert "/etc/passwd" not in ctx.notes[0].body  # der vorgetaeuschte Pfad kommt nicht in die Push-Meldung
    assert next(a for a in ctx.audits if a["action"] == "shield.malware_found")["detail"]["unreliable"] is True


@pytest.mark.asyncio
async def test_a_finding_outside_the_scanned_folders_is_never_quarantined_automatically():
    """Selbst wenn alle Zahlen stimmen (wie im clamd-Modus ohne Zusammenfassung): Der Schnellscan prueft /tmp, /home ... --
    ein Fund fuer /etc/passwd kann nicht von ihm stammen. Nichts wird verschoben, der Mensch bekommt Meldung und Notiz."""
    out = f"/etc/passwd: {EICAR} FOUND\n{SUMMARY_ONE}{MARK}1\n"
    ctx = _FakeCtx(None, {"clamscan -r": out, "confirm_finding": "@@mode=644\n"})
    scans, findings = await _scan_once(ctx)
    assert not any("confirm_finding" in c for c in ctx.commands), ctx.commands
    assert [(f["path"], f["status"]) for f in findings] == [("/etc/passwd", "detected")]
    assert findings[0]["note"].startswith("Der Pfad ist nicht gesichert")
    assert "nicht eindeutig lesbar" in ctx.notes[0].body and "/etc/passwd" not in ctx.notes[0].body
    assert [s["status"] for s in scans] == ["infected"] * 2


@pytest.mark.asyncio
async def test_a_custom_scan_folder_is_the_root_for_its_findings():
    """Ein Scan eines eigenen Ordners: Funde darunter sind in Ordnung, andere nicht."""
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.models import Base

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    out = f"/srv/data/a.sh: {EICAR} FOUND\n{SUMMARY_ONE}{MARK}1\n"
    ctx = _FakeCtx(async_sessionmaker(engine, expire_on_commit=False), {"clamscan -r": out, "confirm_finding": "@@mode=755\n"})
    defender = Defender(ctx)
    import asyncio

    for folder, moved in (("/srv/data", True), ("/srv/other", False)):
        ctx.commands.clear()
        await defender.start_scans(await defender.target_hosts(), "custom", paths=[folder], trigger="manual")
        for _ in range(100):
            await asyncio.sleep(0.02)
            if not defender.is_running("h1", "custom"):
                break
        assert any("confirm_finding" in c for c in ctx.commands) is moved, folder
        for f in await defender.list_findings():
            await defender.apply_action_result(f["id"], "delete", True, "ok")  # fuer den naechsten Durchlauf freiraeumen
    await engine.dispose()


@pytest.mark.asyncio
async def test_a_finding_without_a_readable_line_still_raises_the_alarm():
    """ClamAV endet mit Code 1, aber keine Zeile ist lesbar (Name mit Zeilenumbruch): Vorher "sauber" und
    still. Jetzt ein Fund ohne Pfad, mit Meldung."""
    ctx = _FakeCtx(None, {"clamscan -r": f"/tmp/x\nyy: {EICAR} FOUND\n{SUMMARY_ONE}{MARK}1\n", "confirm_finding": "@@mode=644\n"})
    scans, findings = await _scan_once(ctx)
    assert [(s["status"], s["infected"]) for s in scans] == [("infected", 1)] * 2 and findings == []
    assert len(ctx.notes) == 2 and "Schadsoftware" in ctx.notes[0].title
    assert not any("confirm_finding" in c for c in ctx.commands)


@pytest.mark.asyncio
async def test_a_control_character_in_a_name_is_quarantined_like_any_other_finding():
    """Wagenruecklauf im Namen ist eindeutig lesbar: normale automatische Quarantaene, wie bisher."""
    evil = f"/tmp/a\rb: {EICAR} FOUND\n{SUMMARY_ONE}{MARK}1\n"
    ctx = _FakeCtx(None, {"clamscan -r": evil, "confirm_finding": "@@mode=644\n"})
    _scans, findings = await _scan_once(ctx)
    # Zwei Laeufe nacheinander: jeder findet die Datei neu (die erste liegt schon im Tresor) und verschiebt sie.
    assert [(f["path"], f["status"], f["note"]) for f in findings] == [("/tmp/a\rb", "quarantined", None)] * 2
    assert sum("confirm_finding" in c for c in ctx.commands) == 2 and "1 in Quarantäne" in ctx.notes[0].body


# Das Audit laeuft entkoppelt (audit_job.py): Antwort auf den Start und auf die Abfrage eines fertigen Laufs.
AUDIT_LAUNCHED = "@@launch\n@@method=systemd\n@@pid=42\n"
AUDIT_FINISHED = ("@@rc=0\n@@tail\n@@prio=nice -n 19 ionice -c3\n@@lynis-rc=0\n@@report\n"
                  "warning[]=SSH-7408|Consider hardening SSH configuration|-|-|\nhardening_index=68\nfinish=true\n")


@pytest.mark.asyncio
async def test_audit_notice_names_the_servers_it_covers_and_the_briefing_none():
    """Das Wartungsfenster des Kerns liest nur `payload.host_id` (ein Server)
    oder `payload.host_ids` (Sammelbericht: still nur, wenn alle im Fenster liegen). Das
    Haertungs-Audit nennt seine Server, das Morgen-Briefing nie."""
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.models import Base
    from nodvard_sdk import Host

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    ctx = _FakeCtx(async_sessionmaker(engine, expire_on_commit=False), {"@@launch": AUDIT_LAUNCHED, "@@running": AUDIT_FINISHED})
    defender = Defender(ctx)
    pi = ctx._host
    pve2 = Host(id="h2", name="pve2", display_name="pve2", address="10.0.0.3")

    await defender.run_audits([pi])
    await defender.run_audits([pi, pve2])
    assert [n.title for n in ctx.notes] == [
        "Härtungs-Audit: 1 Warnung(en), 0 Fehler", "Härtungs-Audit: 2 Warnung(en), 0 Fehler",
    ]
    assert ctx.notes[0].payload["host_id"] == "h1" and "host_ids" not in ctx.notes[0].payload
    assert ctx.notes[1].payload["host_ids"] == ["h1", "h2"] and "host_id" not in ctx.notes[1].payload

    ctx.notes.clear()
    await defender.send_briefing()
    assert ctx.notes and "host_id" not in ctx.notes[0].payload and "host_ids" not in ctx.notes[0].payload
    await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(("setting", "clamd"), [({}, False), ({"watch_use_clamdscan": False}, False), ({"watch_use_clamdscan": True}, True)])
async def test_only_the_watch_reads_the_clamdscan_setting(setting, clamd):
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.models import Base

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    ctx = _FakeCtx(async_sessionmaker(engine, expire_on_commit=False), {})
    ctx._settings = lambda: _async_value({"auto_quarantine": True, **setting})
    ctx.settings = SimpleNamespace(get=ctx._settings)
    defender = Defender(ctx)
    host = ctx._host
    for kind in ("watch", "quick", "deep"):
        ids = await defender.start_scans([host], kind, paths=None, trigger="manual")
        assert len(ids) == 1
        await _wait_idle(defender, host.id, kind)
    watch_cmd, quick_cmd, deep_cmd = ctx.commands
    assert ("clamdscan" in watch_cmd) is clamd
    assert "clamdscan --fdpass" in quick_cmd and "clamdscan --fdpass" in deep_cmd
    assert "clamscan -r" in quick_cmd and "clamscan -r" in deep_cmd
    await engine.dispose()


@pytest.mark.asyncio
async def test_scans_and_the_watch_ask_the_helper_first_with_the_same_settings():
    """Ohne root-Anmeldung zuerst `shield-root scan`/`watch` (ab Version 6) mit denselben Angaben wie der alte Befehl."""
    from nodvard_deck_ext_shield.defender import SCAN_LOCK_WAIT_S, SCAN_TIMEOUTS, Defender
    from nodvard_deck_ext_shield.models import Base

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    ctx = _FakeCtx(async_sessionmaker(engine, expire_on_commit=False), {})
    settings = {"exclude_paths": ["/srv/a+b"], "watch_use_clamdscan": True, "max_filesize_mb": 70}
    ctx._settings = lambda: _async_value(settings)
    ctx.settings = SimpleNamespace(get=ctx._settings)
    defender = Defender(ctx)
    for kind in ("quick", "watch"):
        assert len(await defender.start_scans([ctx._host], kind, paths=None, trigger="manual")) == 1
        await _wait_idle(defender, ctx._host.id, kind)
    quick_cmd, watch_cmd = ctx.commands
    mark = MARK_RE.findall(quick_cmd)[0]
    limit = SCAN_TIMEOUTS["quick"]
    old = av.guard_command(av.build_scan_command(av.QUICK_PATHS, max_filesize_mb=70, exclude=["/srv/a+b"], mark=mark,
                                                use_clamd=True),
                           mark=mark, limit_s=limit, wait_s=SCAN_LOCK_WAIT_S)
    args = av.scan_helper_args(av.QUICK_PATHS, max_filesize_mb=70, exclude=["/srv/a+b"], mark=mark, limit_s=limit,
                               wait_s=SCAN_LOCK_WAIT_S, use_clamd=True)
    assert quick_cmd == av.via_helper(args, old, version=av.HELPER_QUICK_SCAN_VERSION, required=False)
    mark = MARK_RE.findall(watch_cmd)[0]
    assert f"sudo -n {av.HELPER} watch {mark} {SCAN_TIMEOUTS['watch']} " in watch_cmd
    assert f" 70 1 /srv/a+b -- {' '.join(av.WATCH_PATHS)}; " in watch_cmd
    await engine.dispose()


async def _async_value(value):
    return value


async def _wait_idle(defender, host_id: str, kind: str) -> None:
    import asyncio

    for _ in range(100):
        await asyncio.sleep(0.02)
        if not defender.is_running(host_id, kind):
            return
    raise AssertionError("Scan wurde nicht fertig")


@pytest.mark.asyncio
@pytest.mark.parametrize("with_previous_scan", [False, True])
async def test_watch_catches_up_after_low_memory(monkeypatch, with_previous_scan):
    from datetime import UTC, datetime, timedelta

    from nodvard_deck_ext_shield import defender as module
    from nodvard_deck_ext_shield.models import Base

    start = datetime(2026, 12, 1, tzinfo=UTC)
    now = start
    monkeypatch.setattr(module, "_now", lambda: now)
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        ctx = _FakeCtx(async_sessionmaker(engine, expire_on_commit=False), {"clamscan": f"Scanned files: 0\n{MARK}0\n"})
        defender = module.Defender(ctx)

        async def watch():
            assert await defender.start_scans([ctx._host], "watch", paths=None, trigger="scheduled")
            await _wait_idle(defender, ctx._host.id, "watch")

        if with_previous_scan:
            await watch()
        created_at = start + timedelta(minutes=1)
        now = start + timedelta(minutes=10)
        ctx.outputs["clamscan"] = (
            "ERROR: Zu wenig freier Arbeitsspeicher: clamscan braucht mindestens 1536 MiB. "
            f"Bitte clamd starten oder Arbeitsspeicher freigeben.\n{MARK}2\n"
        )
        await watch()
        assert "Arbeitsspeicher" in (await defender.list_scans(show_output=True))[0]["error"]

        now = start + timedelta(minutes=20)
        ctx.outputs["clamscan"] = f"Scanned files: 1\n{MARK}0\n"
        await watch()
        window = int(re.search(r"-mmin -(\d+)", ctx.commands[-1]).group(1))
        assert now - timedelta(minutes=window) <= created_at

        now = start + timedelta(minutes=30)
        await watch()
        assert "-mmin -12 " in ctx.commands[-1]
    finally:
        await engine.dispose()


class _SlowCtx(_FakeCtx):
    """Scans bleiben haengen, bis `gate` gesetzt ist -- so laufen sie nachweislich noch."""

    def __init__(self, sessionmaker):
        import asyncio

        super().__init__(sessionmaker, {})
        self.gate = asyncio.Event()

    async def _run(self, host, command, timeout_s=60):
        if "clamscan" in command:
            await self.gate.wait()
        return await super()._run(host, command, timeout_s)


@pytest.mark.asyncio
async def test_never_two_scans_at_once_on_the_same_host(caplog):
    """Waechter und Schnellscan (02:00) bzw. Tiefenscan (So 03:30) liefen
    gleichzeitig -- zwei clamscan mit je ~1 GB RAM auf einem Server."""
    import asyncio
    import logging

    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.models import Base

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    ctx = _SlowCtx(async_sessionmaker(engine, expire_on_commit=False))
    defender = Defender(ctx)
    hosts = await defender.target_hosts()

    async def start(kind, *, wait=False):
        return await defender.start_scans(
            hosts, kind, paths=["/srv"] if kind == "custom" else None, trigger="manual", wait=wait,
        )

    async def finish():
        ctx.gate.set()
        for _ in range(100):
            await asyncio.sleep(0.02)
            if not defender._running:
                break
        assert not defender._running
        ctx.gate.clear()

    # Grosser Scan laeuft: kein zweiter grosser, und der Waechter setzt still aus.
    assert len(await start("quick")) == 1
    with caplog.at_level(logging.DEBUG, logger="nodvard_deck.ext.shield"):
        assert await start("quick") == [] and await start("deep") == [] and await start("custom") == []
        await asyncio.wait_for(start("watch", wait=True), timeout=5)
    assert "shield_watch_skipped_big_scan_running" in caplog.text
    assert [s["kind"] for s in await defender.list_scans(include_watch=True, show_output=True)] == ["quick"]  # kein Datensatz-Spam
    await finish()

    # Laufender (kurzer) Waechter haelt einen grossen Scan nicht auf -- aber danach
    # startet kein weiterer Waechter, solange der grosse laeuft.
    assert len(await start("watch")) == 1
    assert len(await start("deep")) == 1
    await asyncio.wait_for(start("watch", wait=True), timeout=5)
    assert await start("quick") == []
    await finish()
    assert len(await start("watch")) == 1  # alles fertig: Waechter laeuft wieder
    await finish()
    await engine.dispose()


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine echte POSIX-Shell (Git-Bash-sh scheitert an Windows-Pfaden)")
@pytest.mark.parametrize("access", ["root", "sudo"])
def test_as_root_runs_directly_or_via_sudo_and_reports_missing_rights(access):
    identity = "id() { echo 0; }; sudo() { return 1; }; " if access == "root" else (
        'id() { echo 1000; }; sudo() { [ "$1" = -n ] || return 1; shift; echo @@sudo; "$@"; }; '
    )
    wrapped = av.as_root("echo \"hallo $(id -u)\"; echo 'mit '\"'\"'quote'\"'\"")
    out = subprocess.run(["sh", "-c", identity + wrapped], capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    assert "hallo" in out.stdout and "mit 'quote'" in out.stdout
    assert out.stdout.splitlines().count("@@sudo") == (0 if access == "root" else 2)
    # Ohne root und ohne sudo: Pflicht-Befehle brechen mit Hinweis ab, Scans laufen weiter.
    fake_id = "id() { echo 1000; }; sudo() { return 1; }; "
    strict = subprocess.run(["sh", "-c", fake_id + av.as_root("echo geheim")], capture_output=True, text=True)
    assert av.NO_ROOT in strict.stdout and "geheim" not in strict.stdout and strict.returncode == 126
    lenient = subprocess.run(["sh", "-c", fake_id + av.as_root("echo trotzdem", required=False)], capture_output=True, text=True)
    assert lenient.stdout.strip() == "trotzdem"
    assert av.parse_lynis(av.NO_ROOT).error == av.NO_ROOT_MESSAGE


def test_unreadable_folders_do_not_turn_a_scan_red():
    out = f"ERROR: Can't open file or directory /root/.cache\nScanned files: 812\nInfected files: 0\n{MARK}2"
    r = av.parse_scan_output(out, MARK)
    assert (r.status, r.files_scanned) == ("clean", 812)
    assert r.errors == ["ERROR: Can't open file or directory /root/.cache"]


def test_protection_widget_summarises_hosts():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from nodvard_deck_ext_shield.defender_api import build_routers

    class _Def:
        async def overview(self, *, show_output):
            assert show_output is False
            return {
                "summary": {"score": 86, "protected": 1, "hosts": 2, "quarantined": 0, "open_threats": 0},
                "hosts": [
                    {"host_name": "pve2", "clamav_installed": True, "clamav_version": "1.4.3",
                     "last_scan": {"status": "clean"}, "last_audit": {"hardening_index": 65}},
                    {"host_name": "Pi", "clamav_installed": False},
                    # Sauberer Scan, aber Signaturen veraltet: die Kachel darf nicht "sauber" melden.
                    {"host_name": "alt-pve", "clamav_installed": True, "clamav_version": "1.0.7", "signature_stale": True,
                     "last_scan": {"status": "clean"}},
                    # Unbekanntes Signatur-Alter ist kein Beleg fuer "veraltet": bleibt "sauber".
                    {"host_name": "neu-pve", "clamav_installed": True, "clamav_version": "1.4.3", "signature_stale": None,
                     "last_scan": {"status": "clean"}},
                    # Neuestes Audit gescheitert: die Haertung kommt aus dem letzten erfolgreichen Audit.
                    {"host_name": "audit-pve", "clamav_installed": True, "clamav_version": "1.4.3", "signature_stale": False,
                     "last_scan": {"status": "clean"},
                     "last_audit": {"status": "error", "hardening_index": None, "error": "Lynis nicht gefunden"},
                     "last_ok_audit": {"status": "ok", "hardening_index": 71}},
                ],
            }

    ctx = SimpleNamespace(api=SimpleNamespace(current_actor=lambda: None, require_permission=lambda permission: lambda: None))
    read, _ = build_routers(ctx, _Def())
    app = FastAPI()
    app.include_router(read)
    rows = TestClient(app).get("/defender/widgets/protection").json()["data"]
    assert rows[0] == {"title": "Schutzwert 86 / 100", "subtitle": "1/2 Server geschützt · 0 in Quarantäne", "label": "keine Bedrohung", "tone": "good"}
    assert rows[1]["label"] == "sauber" and rows[1]["subtitle"] == "ClamAV 1.4.3 · Härtung 65"
    assert (rows[2]["label"], rows[2]["tone"]) == ("ohne Virenschutz", "warn")
    assert (rows[3]["title"], rows[3]["label"], rows[3]["tone"]) == ("alt-pve", "Signaturen veraltet", "warn")
    assert rows[3]["subtitle"] == "ClamAV 1.0.7"
    assert (rows[4]["label"], rows[4]["tone"]) == ("sauber", "good")
    assert (rows[5]["label"], rows[5]["subtitle"]) == ("sauber", "ClamAV 1.4.3 · Härtung 71")


def test_morgen_briefing_fasst_zusammen() -> None:
    from types import SimpleNamespace

    from nodvard_deck_ext_shield.defender import build_briefing

    overview = {
        "summary": {"score": 86, "protected": 4, "hosts": 5, "open_threats": 0, "quarantined": 1, "findings_30d": 2, "avg_hardening": 64},
        "hosts": [
            {"host_name": "pi-host", "reachable": True, "clamav_installed": True, "freshclam_active": False, "last_scan": None},
            {"host_name": "docker", "reachable": True, "clamav_installed": True, "freshclam_active": True, "last_scan": {"status": "error"}},
        ],
    }
    hosts = [SimpleNamespace(name="a", display_name=None, status=SimpleNamespace(value="up")),
             SimpleNamespace(name="valheim", display_name="Valheim", status=SimpleNamespace(value="down"))]
    title, body, level = build_briefing(overview, hosts)
    assert level == "warning" and "etwas zu tun" in title
    assert "1/2 erreichbar" in body and "Valheim" in body
    assert "pi-host: Signatur-Update aus" in body and "docker: letzter Scan fehlgeschlagen" in body
    assert "Härtung: Ø 64/100" in body

    overview["summary"]["open_threats"] = 1
    assert build_briefing(overview, hosts)[2] == "critical"


def test_briefing_names_waiting_approvals_and_container_crashes() -> None:
    from types import SimpleNamespace

    from nodvard_deck_ext_shield.defender import build_briefing

    overview = {
        "summary": {"score": 90, "protected": 1, "hosts": 1, "open_threats": 0, "quarantined": 0, "findings_30d": 0,
                    "avg_hardening": None},
        "hosts": [{"host_name": "pi", "reachable": True, "clamav_installed": True, "freshclam_active": True, "last_scan": None}],
    }
    hosts = [SimpleNamespace(name="pi", display_name=None, status=SimpleNamespace(value="up"))]
    assert build_briefing(overview, hosts)[2] == "info"

    title, body, level = build_briefing(overview, hosts, waiting=2)
    assert level == "warning" and "etwas zu tun" in title
    assert "Freigaben: 2 Vorschläge warten auf deine Bestätigung (unter „Aktionen“)" in body
    assert "Freigaben: 1 Vorschlag wartet auf deine Bestätigung" in build_briefing(overview, hosts, waiting=1)[1]
    assert "Freigaben" not in build_briefing(overview, hosts, waiting=0)[1]

    crashes = [{"host": "docker", "target": "nginx", "count": 3, "open": False},
               {"host": "docker", "target": "redis", "count": 1, "open": False}]
    title, body, level = build_briefing(overview, hosts, crashes=crashes)
    assert "Container-Abstürze (24 h): nginx auf docker 3×, redis auf docker 1×" in body
    assert level == "info", "erledigte Abstürze stehen da, machen den Bericht aber nicht gelb"
    crashes[1]["open"] = True
    title, body, level = build_briefing(overview, hosts, crashes=crashes)
    assert "redis auf docker 1× (noch offen)" in body and level == "warning"
    many = [{"host": "h", "target": f"c{i}", "count": 1, "open": False} for i in range(6)]
    assert "c3 auf h 1× und 2 weitere" in build_briefing(overview, hosts, crashes=many)[1]


@pytest.mark.asyncio
async def test_send_briefing_counts_crashes_of_the_last_day_and_links_the_approvals():
    from datetime import UTC, datetime, timedelta

    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.models import Base, IncidentRecord

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sm = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(UTC)
    async with sm() as s:
        for i, (target, status, age_h, crash, details) in enumerate([
            ("nginx", "resolved", 1, True, {}), ("nginx", "proposed", 2, True, {}), ("redis", "resolved", 30, True, {}),
            ("db", "open", 1, False, {}),
            # Ein zusammengefasster Vorfall (Absturzschleife) zaehlt mit allen Wiederholungen.
            ("worker", "resolved", 3, True, {"occurrences": 12}),
            # Die KI war nicht erreichbar ("geprueft", aber niemand hat ihn angesehen): gilt als offen.
            ("cron", "reviewed", 4, True, {}),
        ]):
            s.add(IncidentRecord(id=f"i{i}", host_id="h1", host_name="docker", target=target, message="x", is_crash=crash,
                                 details=details, status=status, created_at=now - timedelta(hours=age_h)))
        await s.commit()
    ctx = _FakeCtx(sm, {})

    async def waiting_count():
        return 1

    ctx.actions = FakeActions(waiting_count=waiting_count)
    result = await Defender(ctx).send_briefing()
    assert (
        "Container-Abstürze (24 h): nginx auf docker 2× (noch offen), cron auf docker 1× (noch offen), worker auf docker 12×"
        in result["body"]
    ), "noch offene zuerst, dann die meisten"
    assert "redis" not in result["body"], "älter als 24 Stunden"
    assert "Freigaben: 1 Vorschlag wartet" in result["body"]
    labels = [a["label"] for a in ctx.notes[0].payload["actions"]]
    assert labels == ["Freigaben", "Container-Wache", "Updates"], "was wartet, steht vor den festen Reitern"
    await engine.dispose()


def test_briefing_buttons_put_what_waits_first() -> None:
    from nodvard_deck_ext_shield.defender import briefing_buttons

    crash = [{"host": "h", "target": "c", "count": 1, "open": True}]
    assert [b["label"] for b in briefing_buttons(None, None)] == ["Updates", "Einbruchschutz"]
    assert [b["label"] for b in briefing_buttons(0, crash)] == ["Container-Wache", "Updates", "Einbruchschutz"]
    assert [b["label"] for b in briefing_buttons(2, crash)] == ["Freigaben", "Container-Wache", "Updates"]


@pytest.mark.asyncio
async def test_send_briefing_arrives_even_if_the_crash_list_cannot_be_read():
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.models import Base, IncidentRecord

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    tables = [t for t in Base.metadata.sorted_tables if t.name != IncidentRecord.__tablename__]
    async with engine.begin() as conn:
        await conn.run_sync(lambda c: Base.metadata.create_all(c, tables=tables))
    ctx = _FakeCtx(async_sessionmaker(engine, expire_on_commit=False), {})

    async def waiting_count():
        return 0

    ctx.actions = FakeActions(waiting_count=waiting_count)
    result = await Defender(ctx).send_briefing()
    assert result["title"].startswith("Lagebericht") and "Container-Abstürze" not in result["body"]
    await engine.dispose()


@pytest.mark.asyncio
async def test_send_briefing_without_the_waiting_count_still_arrives():
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.models import Base

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    ctx = _FakeCtx(async_sessionmaker(engine, expire_on_commit=False), {})

    async def broken():
        raise RuntimeError("alter Kern")

    ctx.actions = FakeActions(waiting_count=broken)
    result = await Defender(ctx).send_briefing()
    assert result["title"].startswith("Lagebericht") and "Freigaben" not in result["body"]
    await engine.dispose()


# --- Lagebericht ("Briefing senden"): ehrliche Rueckmeldung, Titel ohne Tageszeit ---------


def test_briefing_title_names_no_time_of_day() -> None:
    """Der Bericht kommt auch auf Knopfdruck um 21:45 Uhr -- "Guten Morgen" waere dann falsch."""
    from nodvard_deck_ext_shield.defender import build_briefing

    host = SimpleNamespace(name="a", display_name=None, status=SimpleNamespace(value="up"))
    ruhig = {"summary": {"score": 90, "protected": 1, "hosts": 1, "open_threats": 0, "quarantined": 0, "findings_30d": 0, "avg_hardening": None},
             "hosts": [{"host_name": "a", "reachable": True, "clamav_installed": True, "freshclam_active": True, "last_scan": None}]}
    assert build_briefing(ruhig, [host])[0] == "Lagebericht – alles im grünen Bereich"
    offen = {**ruhig, "hosts": [{"host_name": "a", "reachable": True, "clamav_installed": False}]}
    assert build_briefing(offen, [host])[0] == "Lagebericht – es gibt etwas zu tun"
    bedroht = {**ruhig, "summary": {**ruhig["summary"], "open_threats": 1}}
    assert build_briefing(bedroht, [host])[0] == "Lagebericht – Bedrohung offen!"
    for title in (build_briefing(x, [host])[0] for x in (ruhig, offen, bedroht)):
        assert "Morgen" not in title


def test_briefing_without_any_server_does_not_rate_or_cheer() -> None:
    from nodvard_deck_ext_shield.defender import build_briefing

    leer = {"summary": {"score": 0, "protected": 0, "hosts": 0, "open_threats": 0, "quarantined": 0, "findings_30d": 0, "avg_hardening": None}, "hosts": []}
    title, body, level = build_briefing(leer, [])
    assert title == "Lagebericht – noch kein Server eingerichtet" and level == "info"
    assert "Schutzwert" not in body and "0/0" not in body
    assert "noch keiner eingerichtet" in body and "Server & Zugänge" in body


def test_briefing_with_servers_but_none_checkable_does_not_cheer() -> None:
    """Server sind eingerichtet, aber keiner ist pruefbar (z. B. ohne SSH-Zugang): nichts wurde geprueft."""
    from nodvard_deck_ext_shield.defender import build_briefing

    host = SimpleNamespace(name="a", display_name=None, status=SimpleNamespace(value="up"))
    nichts = {"summary": {"score": 0, "protected": 0, "hosts": 0, "hosts_known": 1, "open_threats": 0, "quarantined": 0,
                          "findings_30d": 0, "avg_hardening": None}, "hosts": []}
    title, body, level = build_briefing(nichts, [host])
    assert title == "Lagebericht – noch nichts geprüft" and level == "info"
    assert "grünen Bereich" not in title and "Schutzwert" not in body and "0/0" not in body
    assert "noch nichts zu prüfen" in body and "Linux-Server mit SSH-Zugang" in body and "Markierung" in body


def test_briefing_keeps_open_threats_when_no_server_is_checkable() -> None:
    """Die Funde stehen weiter offen (Server entfernt oder SSH-Zugang weg): Titel und Stufe sagen "Bedrohung",
    also muss der Text sie auch nennen."""
    from nodvard_deck_ext_shield.defender import build_briefing

    host = SimpleNamespace(name="a", display_name=None, status=SimpleNamespace(value="up"))
    bedroht = {"summary": {"score": 0, "protected": 0, "hosts": 0, "hosts_known": 1, "open_threats": 2, "quarantined": 1,
                           "findings_30d": 3, "avg_hardening": None}, "hosts": []}
    title, body, level = build_briefing(bedroht, [host])
    assert title == "Lagebericht – Bedrohung offen!" and level == "critical"
    assert "Bedrohungen: 2 offen, 1 in Quarantäne, 3 Funde in 30 Tagen" in body
    assert "Schutzwert" not in body, "bewertet wird trotzdem nichts"
    _, body_gone, level_gone = build_briefing(bedroht, [])
    assert level_gone == "critical" and "Bedrohungen: 2 offen" in body_gone, "auch ganz ohne Server"


def test_push_state_tells_the_truth_about_the_phone() -> None:
    from nodvard_sdk import NotifyResult

    from nodvard_deck_ext_shield.defender import push_state

    assert push_state(NotifyResult(notification_id="n", delivered=True)) == "sent"
    assert push_state(NotifyResult(notification_id="n", delivered=False)) == "not_delivered"
    assert push_state(NotifyResult(notification_id="n", delivered=False, suppressed=True)) == "suppressed"
    # Unter der Mindest-Stufe von ntfy: nicht "zugestellt" und auch kein Fehler beim Einrichten.
    assert push_state(NotifyResult(notification_id="n", delivered=False, skipped=True)) == "skipped"
    assert push_state(NotifyResult(notification_id="n", delivered=True, skipped=False)) == "sent"
    assert push_state(NotifyResult(notification_id="n")) == "unknown", "ältere Kerne wissen es nicht"
    assert push_state(None) == "unknown"


@pytest.mark.asyncio
@pytest.mark.parametrize(("delivered", "suppressed", "expected"), [(True, False, "sent"), (False, False, "not_delivered"), (False, True, "suppressed")])
async def test_send_briefing_reports_whether_the_push_arrived(delivered, suppressed, expected):
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.models import Base
    from nodvard_sdk import NotifyResult

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    ctx = _FakeCtx(async_sessionmaker(engine, expire_on_commit=False), {})

    async def send(n):
        ctx.notes.append(n)
        return NotifyResult(notification_id="n1", delivered=delivered, suppressed=suppressed)

    ctx.notify = SimpleNamespace(send=send)
    result = await Defender(ctx).send_briefing()
    assert result["push"] == expected and result["title"].startswith("Lagebericht")
    assert len(ctx.notes) == 1, "die Meldung steht in jedem Fall unter Meldungen"
    await engine.dispose()


@pytest.mark.asyncio
async def test_briefing_endpoint_refuses_a_second_click_while_one_is_running():
    import asyncio

    from fastapi import HTTPException

    from nodvard_deck_ext_shield.defender_api import build_routers

    started, release = asyncio.Event(), asyncio.Event()
    calls: list[int] = []

    class _Def:
        async def send_briefing(self, updates=None, guard=None):
            calls.append(1)
            started.set()
            await release.wait()
            return {"title": "T", "body": "B", "level": "info", "push": "sent"}

    _, manage = build_routers(SimpleNamespace(api=SimpleNamespace(current_actor=lambda: None, require_permission=lambda permission: lambda: None)), _Def())
    endpoint = next(r.endpoint for r in manage.routes if r.path == "/defender/briefing")
    first = asyncio.create_task(endpoint())
    await started.wait()
    with pytest.raises(HTTPException) as err:
        await endpoint()
    assert err.value.status_code == 409 and "gerade schon" in err.value.detail
    release.set()
    assert (await first)["push"] == "sent"
    assert (await endpoint())["push"] == "sent", "danach geht es wieder"
    assert len(calls) == 2, "der abgewiesene Klick hat kein zweites Briefing angelegt"


def test_protection_widget_without_servers_says_nothing_to_rate():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from nodvard_deck_ext_shield.defender_api import build_routers

    class _Def:
        async def overview(self, *, show_output):
            assert show_output is False
            return {"summary": {"score": 0, "protected": 0, "hosts": 0, "quarantined": 0, "open_threats": 0}, "hosts": []}

    read, _ = build_routers(SimpleNamespace(api=SimpleNamespace(current_actor=lambda: None, require_permission=lambda permission: lambda: None)), _Def())
    app = FastAPI()
    app.include_router(read)
    rows = TestClient(app).get("/defender/widgets/protection").json()["data"]
    assert len(rows) == 1 and "Schutzwert" not in rows[0]["title"]
    assert rows[0]["title"] == "Noch kein Server" and "Füge zuerst einen Server hinzu" in rows[0]["subtitle"]
    assert rows[0]["tone"] == "neutral"


def test_protection_widget_with_servers_but_none_checkable_asks_for_access():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from nodvard_deck_ext_shield.defender_api import build_routers

    class _Def:
        async def overview(self, *, show_output):
            assert show_output is False
            return {"summary": {"score": 0, "protected": 0, "hosts": 0, "hosts_known": 2, "quarantined": 0, "open_threats": 0}, "hosts": []}

    read, _ = build_routers(SimpleNamespace(api=SimpleNamespace(current_actor=lambda: None, require_permission=lambda permission: lambda: None)), _Def())
    app = FastAPI()
    app.include_router(read)
    rows = TestClient(app).get("/defender/widgets/protection").json()["data"]
    assert len(rows) == 1 and rows[0]["title"] == "Noch kein Server prüfbar"
    assert "Füge zuerst einen Server hinzu" not in rows[0]["subtitle"] and "SSH-Zugang" in rows[0]["subtitle"]
    assert rows[0]["tone"] == "neutral"


def test_protection_widget_names_every_requirement_for_a_checkable_server():
    """Prüfbar sind nur Linux-Server mit SSH-Zugang (und, falls eingestellt, der passenden Markierung) --
    der Text nennt nicht nur einen der Gründe."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from nodvard_deck_ext_shield.defender_api import build_routers

    class _Def:
        async def overview(self, *, show_output):
            assert show_output is False
            return {"summary": {"score": 0, "protected": 0, "hosts": 0, "hosts_known": 2, "quarantined": 0, "open_threats": 0}, "hosts": []}

    read, _ = build_routers(SimpleNamespace(api=SimpleNamespace(current_actor=lambda: None, require_permission=lambda permission: lambda: None)), _Def())
    app = FastAPI()
    app.include_router(read)
    subtitle = TestClient(app).get("/defender/widgets/protection").json()["data"][0]["subtitle"]
    assert "Linux-Server mit SSH-Zugang" in subtitle and "Markierung" in subtitle
    assert "Deine Server haben noch keinen SSH-Zugang" not in subtitle


@pytest.mark.parametrize("hosts_known", [0, 2])
def test_protection_widget_shows_open_threats_when_no_server_is_checkable(hosts_known):
    """Offene Funde bleiben offen, auch wenn ihr Server entfernt wurde oder der SSH-Zugang fehlt: die Kachel
    sagt dann nicht "nichts zu bewerten"."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from nodvard_deck_ext_shield.defender_api import build_routers

    class _Def:
        async def overview(self, *, show_output):
            assert show_output is False
            return {"summary": {"score": 0, "protected": 0, "hosts": 0, "hosts_known": hosts_known, "quarantined": 0, "open_threats": 3}, "hosts": []}

    read, _ = build_routers(SimpleNamespace(api=SimpleNamespace(current_actor=lambda: None, require_permission=lambda permission: lambda: None)), _Def())
    app = FastAPI()
    app.include_router(read)
    rows = TestClient(app).get("/defender/widgets/protection").json()["data"]
    assert len(rows) == 1 and "Schutzwert" not in rows[0]["title"]
    assert (rows[0]["label"], rows[0]["tone"]) == ("3 Bedrohungen", "danger")


@pytest.mark.asyncio
async def test_overview_counts_servers_that_are_not_checkable():
    """`hosts` zaehlt nur pruefbare Server; `hosts_known` alle eingerichteten (Server ohne SSH-Zugang gehoeren dazu)."""
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.models import Base

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    ctx = _FakeCtx(async_sessionmaker(engine, expire_on_commit=False), {})
    ctx._host = Host(id="h9", name="ohne-zugang", display_name="Ohne Zugang", address="10.0.0.9", has_credential=False)
    summary = (await Defender(ctx).overview(show_output=True))["summary"]
    assert summary["hosts"] == 0 and summary["hosts_known"] == 1
    await engine.dispose()


def test_long_fragments_with_many_colons_do_not_stall_the_parser():
    """Bruchstueck eines Dateinamens mit Zeilenumbruch: lange Zeile mit vielen ": ", endet nicht auf FOUND.
    Die Fund-Regex darf darauf nicht quadratisch zuruecksetzen (vorher rund eine Minute fuer 3000 solche Zeilen)."""
    import time

    fragment = "/tmp/" + ": a" * 1300
    body = "\n".join([fragment] * 3000) + f"\nScanned files: 1\nInfected files: 0\n{MARK}0"
    start = time.monotonic()
    result = av.parse_scan_output(body, MARK)
    assert time.monotonic() - start < 2.0
    # Ohne FOUND-Zeile und mit Code 0 sind die Bruchstuecke nur Rauschen, kein Fund.
    assert result.status == "clean" and result.findings == []


# --- Echtes clamscan-Format fuer "Can't access file" ----------------------------------------------------------
# clamscan (manager.c, 0.103 bis 1.4): `perror` ("<Pfad>: No such file or directory"), dann "WARNING: <Pfad>: Can't access
# file", Code 2. Vorher erkannte die Auswertung nur "ERROR: Can't access file <Pfad>" (das ist clamdscan), und die
# Absicherung "Code 2 mit fremdem Pfad ist nicht sauber" griff bei clamscan nie.

@pytest.mark.parametrize("error", [
    "WARNING: name: Can't access file",  # Bruchstueck eines Namens mit Zeilenumbruch: nicht absolut
    "WARNING: /etc/passwd: Can't access file",
    "/etc/passwd: No such file or directory",
    "/etc/passwd: No such file or directory\nWARNING: /etc/passwd: Can't access file",
    "WARNING: /tmp/../etc/passwd: Can't access file",
    "WARNING: Can't open file /etc/passwd: Permission denied",
])
def test_code_2_with_a_real_clamscan_message_for_a_foreign_path_is_not_clean(error):
    out = f"{error}\nScanned files: 3\nInfected files: 0\n{MARK}2\n"
    assert av.parse_scan_output(out, MARK).status == "clean"  # ohne Wurzeln wie bisher
    res = av.parse_scan_output(out, MARK, roots=["/tmp"])
    assert (res.status, res.error) == ("error", av.AMBIGUOUS_OUTPUT_MESSAGE)


@pytest.mark.parametrize("error", [
    "WARNING: /tmp/gone.tmp: Can't access file",
    "/tmp/gone.tmp: No such file or directory\nWARNING: /tmp/gone.tmp: Can't access file",
    "WARNING: Can't open file /tmp/secret: Permission denied",
])
def test_code_2_with_a_real_clamscan_message_inside_the_roots_stays_clean_and_visible(error):
    res = av.parse_scan_output(f"{error}\nScanned files: 3\nInfected files: 0\n{MARK}2\n", MARK, roots=["/tmp"])
    assert (res.status, res.files_scanned, res.error) == ("clean", 3, None)
    assert any(e.startswith("WARNING:") and "/tmp/" in e for e in res.errors)  # kein stiller Verlust


def test_a_real_clamscan_message_for_a_foreign_path_makes_an_infected_run_unreliable():
    out = f"WARNING: /etc/passwd: Can't access file\n/tmp/a: {EICAR} FOUND\n{SUMMARY_ONE}{MARK}1\n"
    assert av.parse_scan_output(out, MARK).unreliable is False
    assert av.parse_scan_output(out, MARK, roots=["/tmp"]).unreliable is True


# --- Waechter: sehr lange Pfade --------------------------------------------------------------------------
# `clamscan --file-list` liest je Eintrag hoechstens 1023 Zeichen. Ein laengerer Pfad zerfiel in Stuecke (das zweite konnte
# sogar wieder mit der Wurzel beginnen), die echte Datei blieb ungeprueft, und der Lauf galt als sauber.

def _file_with_path_length(base: Path, total: int) -> Path:
    """Pfad einer (noch nicht angelegten) Datei unter `base`, genau `total` Zeichen lang; die Ordner werden angelegt."""
    cur = base
    while True:
        room = total - len(str(cur)) - 1  # Platz fuer "/" plus naechsten Namen
        if room <= 255:
            assert room >= 1
            return cur / ("f" * room)
        cur = cur / ("d" * 200)
        cur.mkdir(parents=True, exist_ok=True)


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine echte POSIX-Shell")
@pytest.mark.parametrize("clamd", [False, True], ids=["clamscan", "clamdscan"])
def test_watch_checks_a_path_of_1023_bytes_or_more_as_an_argument_never_from_the_list(tmp_path, clamd):
    watched = tmp_path / "watched"
    watched.mkdir()
    normal = watched / "ok.sh"
    normal.write_text("echo hi")
    just_fits = _file_with_path_length(watched, 1022)  # passt noch in einen Lesevorgang von fgets
    just_fits.write_text("harmlos")
    too_long = _file_with_path_length(watched / "x", 1023)
    too_long.write_text("EICAR")
    _clamav_like(tmp_path, clamd=clamd)
    out, _mark, res = _run_watch_raw(tmp_path, watched, clamd=clamd)
    assert sorted(_logged(tmp_path, "list")) == sorted([str(normal), str(just_fits)]), out
    assert _logged(tmp_path, "args") == [str(too_long)], out
    assert (res.status, res.unreliable, res.files_scanned) == ("infected", True, 3), out
    assert [p for p, _s in res.findings] == [str(too_long)]
    assert "Can't access" not in out


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine echte POSIX-Shell")
@pytest.mark.parametrize("clamd", [False, True], ids=["clamscan", "clamdscan"])
def test_watch_does_not_report_clean_for_a_harmless_or_infected_long_path_alone(tmp_path, clamd):
    """Genau eine neue Datei, ihr Pfad ist zu lang fuer die Liste: vorher zwei Stuecke, "Can't access file" und ein Lauf
    ohne geprueften Inhalt, der als sauber galt. Jetzt wird sie geprueft (zaehlt mit) und ein Fund bleibt ein Fund."""
    watched = tmp_path / "watched"
    watched.mkdir()
    long_file = _file_with_path_length(watched, 1200)
    long_file.write_text("EICAR")
    _clamav_like(tmp_path, clamd=clamd)
    out, _mark, res = _run_watch_raw(tmp_path, watched, clamd=clamd)
    assert (res.status, res.files_scanned) == ("infected", 1), out
    assert _logged(tmp_path, "list") == []
    long_file.write_text("harmlos")
    (tmp_path / "log.args").unlink()
    out, _mark, res = _run_watch_raw(tmp_path, watched, clamd=clamd)
    assert (res.status, res.files_scanned, res.unreliable, res.errors) == ("clean", 1, False, []), out


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine echte POSIX-Shell")
def test_watch_with_a_long_path_whose_second_piece_starts_with_the_root_again_is_not_clean(tmp_path):
    """Ein denkbarer Angriff: Die Ordnernamen sind so gewaehlt, dass das Stueck nach Byte 1023 wieder mit der
    Wurzel beginnt (`<1023 Zeichen>/tmp/.../watched/evil.sh`). Ein Stueck unter der Wurzel galt nicht als fremd -- darum
    reicht eine bessere Regex allein nicht: Der Pfad muss gar nicht erst in die Liste."""
    watched = tmp_path / "watched"
    watched.mkdir()
    chain = _file_with_path_length(watched, 1023)  # genau 1023 Zeichen, hier als Ordner
    chain.mkdir()
    sneaky_dir = Path(str(chain) + str(watched))  # ab Byte 1023 beginnt der Pfad wieder mit der Wurzel
    sneaky_dir.mkdir(parents=True)
    sneaky = sneaky_dir / "evil.sh"
    sneaky.write_text("EICAR")
    _clamav_like(tmp_path)
    out, _mark, res = _run_watch_raw(tmp_path, watched)
    assert _logged(tmp_path, "args") == [str(sneaky)], out
    assert _logged(tmp_path, "list") == []
    assert res.status == "infected" and [p for p, _s in res.findings] == [str(sneaky)], out
    assert res.unreliable is True


# --- Waechter: Obergrenze von 2000 Dateien ---------------------------------------------------------------

_LIGHT_CLAMAV = r"""#!/bin/sh
# Schlanke Attrappe fuer Laeufe mit tausenden Dateien: zaehlt die Liste, ohne jede Datei zu lesen. Gibt es die Datei
# `@LOG@.firstbad`, gilt die ERSTE Zeile der Liste als Fund. Dateien auf der Kommandozeile werden einzeln gelesen
# (Inhalt "EICAR" ist ein Fund) und NUL-getrennt in `@LOG@.args` protokolliert.
list=; nosum=
for a in "$@"; do case "$a" in --file-list=*) list="${a#--file-list=}";; --no-summary) nosum=1;; esac; done
n=0; inf=0
if [ -n "$list" ]; then
  n=$(wc -l < "$list" | tr -d ' ')
  if [ -e "@LOG@.firstbad" ]; then printf '%s: Win.Test.EICAR_HC-1 FOUND\n' "$(head -n 1 "$list")"; inf=1; fi
else
  for f in "$@"; do
    case "$f" in -*) ;; *) printf '%s\0' "$f" >> "@LOG@.args"; n=$((n+1))
      if grep -q EICAR "$f" 2>/dev/null; then printf '%s: Win.Test.EICAR_HC-1 FOUND\n' "$f"; inf=$((inf+1)); fi;; esac
  done
fi
if [ -z "$nosum" ]; then echo; echo "----------- SCAN SUMMARY -----------"; echo "Scanned files: $n"; echo "Infected files: $inf"; fi
[ "$inf" -gt 0 ] && exit 1
exit 0
"""


def _light_clamav(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    (bin_dir / "clamscan").write_text(_LIGHT_CLAMAV.replace("@LOG@", str(tmp_path / "log")))
    (bin_dir / "clamscan").chmod(0o755)


def _many_files(folder: Path, count: int) -> None:
    folder.mkdir(exist_ok=True)
    for i in range(count):
        (folder / f"f{i}").touch()


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine echte POSIX-Shell")
@pytest.mark.parametrize("count, skipped", [(2000, 0), (2001, 1), (2003, 3), (4500, 2500)])
def test_watch_never_reports_clean_when_it_checked_only_the_first_2000_files(tmp_path, count, skipped):
    """Mehr als 2000 neue Dateien: Die Shell zaehlt den Rest und schreibt `Skipped files: N` direkt vor die Marke. Vorher
    verwarf `cat > /dev/null` den Rest ohne Spur, und der Lauf meldete "sauber"."""
    watched = tmp_path / "watched"
    _many_files(watched, count)
    _light_clamav(tmp_path)
    out, mark, res = _run_watch_raw(tmp_path, watched)
    assert res.files_scanned == min(count, 2000), out
    if skipped == 0:
        assert "Skipped files" not in out
        assert (res.status, res.skipped, res.unreliable) == ("clean", 0, False)
        return
    assert out.rstrip().splitlines()[-2:] == [f"Skipped files: {skipped}", f"{mark}0"], out[-300:]
    assert (res.status, res.skipped, res.unreliable) == ("error", skipped, True)
    assert res.error == f"Der Wächter hat nur 2000 von {2000 + skipped} neuen Dateien geprüft, der Rest blieb ungeprüft. " \
                        "Ohne gespeicherten Fortschritt können diese Dateien aus dem Suchfenster fallen. " \
                        "Bitte einen Schnell- oder Tiefenscan starten."


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine echte POSIX-Shell")
def test_a_finding_in_a_capped_watch_run_is_never_moved_automatically(tmp_path):
    watched = tmp_path / "watched"
    _many_files(watched, 2005)
    _light_clamav(tmp_path)
    (tmp_path / "log.firstbad").touch()
    out, _mark, res = _run_watch_raw(tmp_path, watched)
    assert (res.status, res.infected, res.skipped) == ("infected", 1, 5), out
    assert res.unreliable is True and res.paths_unsure is False  # der Pfad ist lesbar, aber der Lauf war unvollstaendig


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine echte POSIX-Shell")
def test_watch_still_checks_files_with_a_line_break_when_there_are_more_than_2000_new_files(tmp_path):
    """Die Zeile `cat`/Rest-Lesen haelt die Pipe leer, damit `find` nicht per SIGPIPE stirbt, bevor es die Dateien mit
    Sondernamen an den Sonderlauf uebergibt. Ohne sie wuerde eine Datei mit Umbruch im Namen (und Schadcode) bei mehr als
    2000 neuen Dateien still nicht geprueft: dieser Test wird dann rot."""
    watched = tmp_path / "watched"
    _many_files(watched, 2600)
    evil = watched / "evil\nname"
    evil.write_text("EICAR")
    _light_clamav(tmp_path)
    out, _mark, res = _run_watch_raw(tmp_path, watched)
    assert _logged(tmp_path, "args") == [str(evil)], out[-400:]
    assert (res.status, res.unreliable) == ("infected", True), out[-400:]
    assert res.skipped == 600 and res.files_scanned == 2001  # 2000 aus der Liste plus die Sonderdatei


def test_a_file_name_cannot_hide_the_skipped_files_line_and_the_last_one_counts():
    forged = f"/tmp/x\nSkipped files: 0\n/tmp/q: {EICAR} FOUND\n{SUMMARY_ONE}Skipped files: 4\n{MARK}1\n"
    res = av.parse_scan_output(forged, MARK, roots=["/tmp"])
    assert (res.status, res.skipped, res.unreliable) == ("infected", 4, True)
    # Eine Zeile "Skipped files: 9" in einem Namen, ohne echte Zeile dahinter, macht nur vorsichtiger
    res = av.parse_scan_output(f"/tmp/a: {EICAR} FOUND\n{SUMMARY_ONE}{MARK}1\n", MARK, roots=["/tmp"])
    assert (res.skipped, res.unreliable) == (0, False)


def test_a_clean_run_with_skipped_files_is_an_error_not_clean():
    out = f"Scanned files: 2000\nInfected files: 0\nSkipped files: 12\n{MARK}0\n"
    res = av.parse_scan_output(out, MARK, roots=["/tmp"])
    assert (res.status, res.files_scanned, res.skipped, res.unreliable) == ("error", 2000, 12, True)
    assert "2000 von 2012" in (res.error or "")
    # auch mit Code 2 (eine Datei war zwischen find und Scan verschwunden)
    res = av.parse_scan_output(f"WARNING: /tmp/g: Can't access file\nScanned files: 2000\n"
                               f"Skipped files: 12\n{MARK}2\n", MARK, roots=["/tmp"])
    assert (res.status, res.skipped) == ("error", 12)


# --- Aufgeloeste Wurzeln (Symlinks) ----------------------------------------------------------------------
# ClamAV 1.0 (clamscan) und clamdscan melden den aufgeloesten Pfad: Ist `/home` ein Link auf `/data/home`, kommt
# `/data/home/x: ... FOUND` zurueck. Die Shell loest die Wurzeln selbst auf (erste Zeilen der Ausgabe).

ROOTS = "@@scan-roots-0123456789abcdef="


def test_a_finding_under_the_resolved_root_is_reliable_and_one_outside_both_roots_is_not():
    ok = f"{ROOTS}/data/home\n/data/home/x.sh: {EICAR} FOUND\n{SUMMARY_ONE}{MARK}1\n"
    res = av.parse_scan_output(ok, MARK, roots=["/home"])
    assert (res.status, res.unreliable, res.findings) == ("infected", False, [("/data/home/x.sh", EICAR)])
    # die eingetragene Wurzel gilt weiter
    again = f"{ROOTS}/data/home\n/home/x.sh: {EICAR} FOUND\n{SUMMARY_ONE}{MARK}1\n"
    assert av.parse_scan_output(again, MARK, roots=["/home"]).unreliable is False
    # ... und was unter keiner von beiden liegt, nie
    other = f"{ROOTS}/data/home\n/etc/passwd: {EICAR} FOUND\n{SUMMARY_ONE}{MARK}1\n"
    assert av.parse_scan_output(other, MARK, roots=["/home"]).unreliable is True
    # ohne die Zeilen der Shell (alte Ausgabe) bleibt der aufgeloeste Pfad fremd
    assert av.parse_scan_output(ok.split("\n", 1)[1], MARK, roots=["/home"]).unreliable is True


def test_a_link_inside_the_root_pointing_to_etc_does_not_make_a_finding_in_etc_reliable():
    out = f"{ROOTS}/srv/data\n/etc/passwd: {EICAR} FOUND\n{SUMMARY_ONE}{MARK}1\n"
    assert av.parse_scan_output(out, MARK, roots=["/srv/data"]).unreliable is True


@pytest.mark.parametrize("resolved", ["/", "relative/dir", "", "/data/ho\rme"])
def test_a_resolved_root_that_widens_the_check_is_ignored(resolved):
    """Zeigt eine Wurzel per Link auf `/`, darf das die Pruefung nicht auf alles ausweiten."""
    out = f"{ROOTS}{resolved}\n/etc/passwd: {EICAR} FOUND\n{SUMMARY_ONE}{MARK}1\n"
    assert av.parse_scan_output(out, MARK, roots=["/home"]).unreliable is True
    # ist die eingetragene Wurzel selbst `/` (Tiefenscan), ist `/` in Ordnung
    assert av.parse_scan_output(out, MARK, roots=["/"]).unreliable is False


def test_only_the_first_lines_count_as_resolved_roots_a_file_name_cannot_add_one():
    out = (f"{ROOTS}/home\n/home/a\n{ROOTS}/\n/etc/passwd: {EICAR} FOUND\n"  # Zeile 3 stammt aus einem Dateinamen
           f"{SUMMARY_ONE}{MARK}1\n")
    assert av.parse_scan_output(out, MARK, roots=["/home"]).unreliable is True
    # zwei Wurzeln, zwei Zeilen am Anfang, die dritte zaehlt nicht mehr
    two = f"{ROOTS}/home\n{ROOTS}/data/tmp\n/data/tmp/x: {EICAR} FOUND\n{ROOTS}/\n{SUMMARY_ONE}{MARK}1\n"
    res = av.parse_scan_output(two, MARK, roots=["/home", "/tmp"])
    assert (res.status, res.unreliable) == ("infected", False)


def _symlink_setup(tmp_path: Path) -> tuple[Path, Path, Path]:
    real = tmp_path / "data" / "home"
    real.mkdir(parents=True)
    link = tmp_path / "home"
    link.symlink_to(real)
    other = tmp_path / "other"
    other.mkdir()
    return real, link, other


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine echte POSIX-Shell und Symlinks")
def test_the_command_resolves_each_root_in_its_first_lines(tmp_path):
    real, link, _other = _symlink_setup(tmp_path)
    a_file = real / "file.txt"
    a_file.write_text("x")
    odd = tmp_path / "odd\nname"
    odd.mkdir()
    gone = tmp_path / "gone"
    roots = [str(link), str(a_file), str(odd), str(gone)]
    mark = av.new_rc_mark()
    for cmd in (av.build_scan_command(roots, mark=mark), av.build_watch_command(roots, minutes=5, mark=mark)):
        _light_clamav(tmp_path)
        out = _run_raw(tmp_path, cmd)
        label = "@@scan-roots-" + mark[len("@@scan-rc-"):-1] + "="
        # Ein Pfad mit Zeilenumbruch ergibt eine leere Zeile; ein fehlender Pfad bleibt, wie er ist (`readlink -f`).
        assert out.split("\n")[:4] == [f"{label}{real.resolve()}", f"{label}{a_file.resolve()}", label, f"{label}{gone}"], out[:600]


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine echte POSIX-Shell und Symlinks")
@pytest.mark.parametrize("kind", ["scan", "watch"])
def test_a_root_that_is_a_symlink_is_scanned_and_its_finding_stays_reliable(tmp_path, kind):
    """ClamAV 1.0 meldet den aufgeloesten Pfad (`/data/home/...` statt `/home/...`). Vorher galt so ein Fund als unsicher
    und kam nie automatisch in Quarantaene; der Waechter ging an einer Wurzel, die selbst ein Link ist, sogar ohne
    Meldung vorbei (`find` folgt ihr ohne `-H` nicht)."""
    real, link, _other = _symlink_setup(tmp_path)
    (real / "evil.sh").write_text("EICAR")
    (tmp_path / "log.resolve").touch()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    if kind == "scan":
        # `clamscan -r <Wurzel>` wie ClamAV 1.0: aufgeloester Pfad, Zusammenfassung
        (bin_dir / "clamscan").write_text(
            "#!/bin/sh\nfor a in \"$@\"; do last=\"$a\"; done\n"
            "hits=$(find -L \"$last\" -type f | while read -r f; do grep -q EICAR \"$f\" && "
            "printf '%s: Win.Test.EICAR_HC-1 FOUND\\n' \"$(readlink -f \"$f\")\"; done)\n"
            "[ -n \"$hits\" ] && printf '%s\\n\\nScanned files: 1\\nInfected files: 1\\n' \"$hits\" && exit 1\n"
            "echo 'Scanned files: 1'; exit 0\n")
        (bin_dir / "clamscan").chmod(0o755)
        mark = av.new_rc_mark()
        out = _run_raw(tmp_path, av.build_scan_command([str(link)], mark=mark))
    else:
        _clamav_like(tmp_path)
        mark = av.new_rc_mark()
        out = _run_raw(tmp_path, av.build_watch_command([str(link)], minutes=5, mark=mark))
    res = av.parse_scan_output(out, mark, roots=[str(link)])
    assert (res.status, res.unreliable, res.findings) == (
        "infected", False, [(str(real.resolve() / "evil.sh"), "Win.Test.EICAR_HC-1")]), out
    # Ohne die Zeilen der Shell (alter Befehl) waere derselbe Fund unsicher gewesen
    assert av.parse_scan_output(out.split("\n", 1)[1], mark, roots=[str(link)]).unreliable is True


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine echte POSIX-Shell und Symlinks")
def test_a_link_inside_the_root_to_another_folder_never_makes_its_findings_reliable(tmp_path):
    real, _link, other = _symlink_setup(tmp_path)
    (other / "secret.sh").write_text("EICAR")
    (real / "inner").symlink_to(other)
    (tmp_path / "log.resolve").touch()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "clamscan").write_text(
        "#!/bin/sh\nfor a in \"$@\"; do last=\"$a\"; done\n"
        "hits=$(find -L \"$last\" -type f | while read -r f; do grep -q EICAR \"$f\" && "
        "printf '%s: Win.Test.EICAR_HC-1 FOUND\\n' \"$(readlink -f \"$f\")\"; done)\n"
        "[ -n \"$hits\" ] && printf '%s\\n\\nScanned files: 1\\nInfected files: 1\\n' \"$hits\" && exit 1\n"
        "echo 'Scanned files: 1'; exit 0\n")
    (bin_dir / "clamscan").chmod(0o755)
    mark = av.new_rc_mark()
    out = _run_raw(tmp_path, av.build_scan_command([str(real)], mark=mark))
    res = av.parse_scan_output(out, mark, roots=[str(real)])
    assert res.status == "infected" and res.findings[0][0] == str(other.resolve() / "secret.sh"), out
    assert res.unreliable is True


# --- Defender: Obergrenze im Ablauf -----------------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_capped_watch_run_without_findings_is_shown_as_an_error():
    out = f"Scanned files: 2000\nSkipped files: 7\n{MARK}0\n"
    ctx = _FakeCtx(None, {"--file-list": out})
    scans, findings = await _scan_once(ctx, "watch")
    # Zwei gedeckelte Laeufe nacheinander: eine Zeile (der zweite ersetzt den ersten), nicht zwei.
    assert [(s["status"], s["files_scanned"]) for s in scans] == [("error", 2000)]
    assert "2000 von 2007" in scans[0]["error"] and findings == []
    assert not ctx.notes  # keine Push-Meldung fuer einen unvollstaendigen, sonst sauberen Lauf


CAPPED = f"Scanned files: 2000\nSkipped files: 7\n{MARK}0\n"
CLEAN_WATCH = f"Scanned files: 4\nInfected files: 0\n{MARK}0\n"


@pytest.mark.asyncio
async def test_quick_scan_runs_a_deferred_watch_between_sections(monkeypatch):
    from datetime import UTC, datetime, timedelta

    from nodvard_deck_ext_shield import defender as module
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.models import Base

    now = datetime.now(UTC)
    monkeypatch.setattr(module, "_now", lambda: now)
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        ctx = _FakeCtx(
            async_sessionmaker(engine, expire_on_commit=False), {"clamscan -r": CLEAN_WATCH, "--file-list": CLEAN_WATCH},
        )
        ctx.settings.get = mock.AsyncMock(return_value={"quick_scan_sections": True, "watch_interval_min": 10})
        defender = Defender(ctx)
        calls = []
        watch_windows = []
        scan_on_host = defender._scan_on_host

        async def scan(host, scan_id, kind, paths, settings, **kwargs):
            nonlocal now
            if kind == "quick" and paths == ["/home"]:
                await defender.start_scans([host], "watch", paths=None, trigger="schedule", wait=True)
                now += timedelta(minutes=125)
                await defender.start_scans([host], "watch", paths=None, trigger="schedule", wait=True)
            if kind == "watch":
                assert defender.is_running(host.id, "quick")
            result = await scan_on_host(host, scan_id, kind, paths, settings, **kwargs)
            if not result[0].busy:
                calls.append((kind, paths))
                if kind == "watch":
                    watch_windows.append(result[2])
            return result

        defender._scan_on_host = scan
        await defender.start_scans([ctx._host], "quick", paths=["/home", "/var/www", "/srv"], trigger="schedule", wait=True)
        assert [(kind, paths[0]) for kind, paths in calls] == [
            ("quick", "/home"), ("watch", "/tmp"), ("quick", "/var/www"), ("quick", "/srv"),
        ]
        assert watch_windows == [137]
        assert {(row["kind"], row["status"]) for row in await defender.list_scans(include_watch=True, show_output=True)} == {
            ("quick", "clean"), ("watch", "clean"),
        }
    finally:
        await engine.dispose()


async def _watch_runs(ctx, steps):
    """Fuehrt nacheinander Laeufe aus (je Schritt: (Server, Art, Ausgabe der Attrappe)) und gibt alle Scan-Zeilen zurueck,
    auch die sauberen des Waechters, aelteste zuerst."""
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.models import Base

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    ctx._sm = async_sessionmaker(engine, expire_on_commit=False)
    defender = Defender(ctx)
    for host, kind, out in steps:
        ctx.outputs = {"--file-list": out, "clamscan -r": out}
        await defender.start_scans([host], kind, paths=None, trigger="schedule")
        await _wait_idle(defender, host.id, kind)
    rows = list(reversed(await defender.list_scans(include_watch=True, show_output=True)))
    await engine.dispose()
    return rows


@pytest.mark.asyncio
async def test_many_capped_watch_runs_in_a_row_leave_one_line_per_server():
    """Gedeckelte Wächter-Läufe lassen je Server eine Zeile stehen und erhalten echte Scans."""
    from nodvard_sdk import Host

    ctx = _FakeCtx(None, {})
    h1, h2 = ctx._host, Host(id="h2", name="pve2", display_name="pve2", address="10.0.0.3")
    ctx.hosts.list = mock.AsyncMock(return_value=[h1, h2])
    rows = await _watch_runs(ctx, [(h1, "quick", CLEAN_WATCH)] + [(h1, "watch", CAPPED)] * 5 + [(h2, "watch", CAPPED)] * 2)
    assert [(r["host_id"], r["kind"], r["status"]) for r in rows] == [
        ("h1", "quick", "clean"), ("h1", "watch", "error"), ("h2", "watch", "error")]
    assert all("2000 von 2007" in r["error"] for r in rows[1:])


@pytest.mark.asyncio
async def test_a_clean_run_a_finding_or_another_error_between_capped_runs_keeps_both_lines():
    ctx = _FakeCtx(None, {})
    hit = f"/tmp/evil.sh: {EICAR} FOUND\nScanned files: 5\nInfected files: 1\n{MARK}1\n"
    broken = f"ERROR: Malformed database\n{MARK}2\n"
    h1 = ctx._host
    rows = await _watch_runs(ctx, [
        (h1, "watch", CAPPED), (h1, "watch", CLEAN_WATCH), (h1, "watch", CAPPED),   # sauber dazwischen: zwei Zeilen
        (h1, "watch", hit), (h1, "watch", CAPPED),                                  # Fund davor bleibt stehen
        (h1, "watch", broken), (h1, "watch", CAPPED),                               # anderer Fehler davor bleibt stehen
    ])
    assert [r["status"] for r in rows] == ["error", "clean", "error", "infected", "error", "error", "error"]
    assert [bool(r["error"] and r["error"].startswith("Der Wächter hat nur")) for r in rows] == [
        True, False, True, False, True, False, True]


@pytest.mark.asyncio
async def test_a_capped_watch_run_only_ever_replaces_a_watch_line():
    """Selbst eine Zeile mit demselben Text (hier: ein Scan, der nicht der Waechter ist) bleibt stehen."""
    ctx = _FakeCtx(None, {})
    h1 = ctx._host
    rows = await _watch_runs(ctx, [(h1, "quick", CAPPED), (h1, "watch", CAPPED)])
    assert [(r["kind"], r["status"]) for r in rows] == [("quick", "error"), ("watch", "error")]


@pytest.mark.asyncio
async def test_a_finding_in_a_capped_watch_run_is_not_quarantined_automatically_and_says_why():
    out = f"/tmp/evil.sh: {EICAR} FOUND\nScanned files: 2000\nInfected files: 1\nSkipped files: 7\n{MARK}1\n"
    ctx = _FakeCtx(None, {"--file-list": out, "confirm_finding": "@@mode=755\n"})
    scans, findings = await _scan_once(ctx, "watch")
    assert not any("confirm_finding" in c for c in ctx.commands), ctx.commands
    assert [(f["path"], f["status"]) for f in findings] == [("/tmp/evil.sh", "detected")]
    assert findings[0]["note"] is None  # der Pfad ist gesichert, nur der Lauf war unvollstaendig
    assert "2000 von 2007" in scans[0]["error"] and "nichts automatisch verschoben" in scans[0]["error"]
    assert "2000 von 2007" in ctx.notes[0].body and "nichts automatisch verschoben" in ctx.notes[0].body
    assert "Ohne gespeicherten Fortschritt" in scans[0]["error"] and "Ohne gespeicherten Fortschritt" in ctx.notes[0].body
    assert "nicht eindeutig lesbar" not in ctx.notes[0].body


@pytest.mark.asyncio
async def test_a_finding_in_a_capped_run_with_an_unsafe_path_names_both_reasons():
    """Obergrenze und Sondername zugleich: Hinweis am Scan und in der Push-Meldung nennen beides, der Fund bekommt die Notiz
    zum unsicheren Pfad, und nichts wird verschoben."""
    from nodvard_deck_ext_shield.defender import UNRELIABLE_NOTE

    out = (f"/tmp/evil.sh: {EICAR} FOUND\nScanned files: 2000\nInfected files: 1\n"
           f"Unusual file names: 1\nSkipped files: 7\n{MARK}1\n")
    ctx = _FakeCtx(None, {"--file-list": out, "confirm_finding": "@@mode=755\n"})
    scans, findings = await _scan_once(ctx, "watch")
    assert not any("confirm_finding" in c for c in ctx.commands), ctx.commands
    assert [(f["path"], f["status"], f["note"]) for f in findings] == [("/tmp/evil.sh", "detected", UNRELIABLE_NOTE)]
    for text in (scans[0]["error"], ctx.notes[0].body):
        assert "2000 von 2007" in text and "nicht eindeutig lesbar" in text and "unsicheren Funde wurden nicht automatisch verschoben" in text
    assert scans[0]["status"] == "infected"


@pytest.mark.asyncio
async def test_a_finding_after_an_abort_keeps_a_path_warning_and_the_capped_sentence():
    out = f"/tmp/evil.sh: {EICAR} FOUND\nScanned files: 2000\nInfected files: 1\nSkipped files: 7\n"
    ctx = _FakeCtx(None, {"--file-list": out, "confirm_finding": "@@mode=755\n"})
    scans, findings = await _scan_once(ctx, "watch")
    assert not any("confirm_finding" in c for c in ctx.commands), ctx.commands
    assert "abgebrochen" in findings[0]["note"] and "Grund ist unbekannt" in findings[0]["note"]
    assert "nachsehen" in findings[0]["note"]
    for text in (scans[0]["error"], ctx.notes[0].body):
        assert "abgebrochen" in text and "2000 von 2007" in text and "nichts automatisch verschoben" in text


@pytest.mark.asyncio
@pytest.mark.parametrize(("reason", "label", "detail"), [
    ("ERROR: Can't open file /tmp/private: Permission denied\n", "watch-standalone", "Permission denied"),
    ("Total errors: 1\n", "fallback", "konnte es 1 Datei(en) oder Ordner nicht lesen"),
    ("", "watch-error=139", "Code 139 ohne Fehlermeldung"),
])
async def test_watch_saves_both_an_odd_name_finding_and_a_scan_error(monkeypatch, reason, label, detail):
    from nodvard_deck_ext_shield import defender as df

    monkeypatch.setattr(df.av, "new_rc_mark", lambda: MARK)
    word, sep, code = label.partition("=")
    out = (
        f"/tmp/odd\nname: {EICAR} FOUND\nScanned files: 1\nInfected files: 0\n{reason}"
        f"{av._run_label(MARK, word)}{sep}{code}\nUnusual file names: 1\n{MARK}1\n"
    )
    ctx = _FakeCtx(None, {"--file-list": out})
    scans, _ = await _scan_once(ctx, "watch")
    assert scans[0]["status"] == "infected" and scans[0]["infected"] == 1
    assert detail in scans[0]["error"]
    assert detail in ctx.notes[0].body


@pytest.mark.asyncio
async def test_a_finding_with_exit_minus_one_keeps_the_abort_reason_unknown_in_all_three_places():
    out = f"/tmp/evil.sh: {EICAR} FOUND\nScanned files: 5\nInfected files: 1\n"
    ctx = _FakeCtx(None, {"--file-list": out})
    run = ctx._run

    async def without_exit_status(host, command, timeout_s=60):
        result = await run(host, command, timeout_s)
        if "--file-list" in command:
            result.exit_code = -1
        return result

    ctx.exec.run = without_exit_status
    scans, findings = await _scan_once(ctx, "watch")
    texts = (scans[0]["error"], findings[0]["note"], ctx.notes[0].body)
    assert all("Grund ist unbekannt" in text for text in texts)
    assert all("Verbindung" not in text for text in texts)


@pytest.mark.asyncio
async def test_a_running_scan_found_after_a_deck_restart_names_the_restart():
    from datetime import UTC, datetime

    from nodvard_deck_ext_shield.defender import RESTART_REASON, Defender
    from nodvard_deck_ext_shield.models import Base, ScanRecord

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    ctx = _FakeCtx(async_sessionmaker(engine, expire_on_commit=False), {})
    async with ctx.db.session() as session:
        session.add(ScanRecord(
            id="unterbrochen", host_id="h1", host_name="pi", kind="quick", paths=["/tmp"], trigger="manual",
            status="running", infected=0, started_at=datetime.now(UTC),
        ))
    defender = Defender(ctx)
    assert await defender.abort_interrupted_scans() == 1
    [scan] = await defender.list_scans(show_output=True)
    assert RESTART_REASON in scan["error"]
    assert "Scan auf dem Server kann noch laufen" in scan["error"]
    assert "Zeit" not in scan["error"] and "Verbindung" not in scan["error"]
    await engine.dispose()


@pytest.mark.asyncio
async def test_a_known_finding_without_a_note_gets_the_abort_note_after_an_abort():
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.models import Base

    clean = f"/tmp/evil.sh: {EICAR} FOUND\nScanned files: 5\nInfected files: 1\n{MARK}1\n"
    cut = f"/tmp/evil.sh: {EICAR} FOUND\nScanned files: 5\nInfected files: 1\n"
    ctx = _FakeCtx(None, {"--file-list": clean, "confirm_finding": "@@mode=000\n"})
    ctx.settings.get = mock.AsyncMock(return_value={"auto_quarantine": False})
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    ctx._sm = async_sessionmaker(engine, expire_on_commit=False)
    defender = Defender(ctx)
    try:
        first_id = None
        for out in (clean, cut):
            ctx.outputs["--file-list"] = out
            [scan_id] = await defender.start_scans(
                await defender.target_hosts(), "watch", paths=None, trigger="manual", wait=True,
            )
            [finding] = await defender.list_findings()
            assert finding["path"] == "/tmp/evil.sh" and finding["status"] == "detected"
            assert finding["scan_id"] == scan_id
            if first_id is None:
                first_id = finding["id"]
                assert finding["note"] is None
            else:
                assert finding["id"] == first_id
                assert "Grund ist unbekannt" in finding["note"]
        assert not any("confirm_finding" in command for command in ctx.commands)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("with_abort_note", [False, True])
async def test_a_known_finding_keeps_notes_from_both_scans(with_abort_note):
    from nodvard_deck_ext_shield.defender import ABORTED_NOTE, UNRELIABLE_NOTE, Defender
    from nodvard_deck_ext_shield.models import Base

    clean = f"/tmp/evil.sh: {EICAR} FOUND\nScanned files: 5\nInfected files: 1\n{MARK}1\n"
    cut = f"/tmp/evil.sh: {EICAR} FOUND\nScanned files: 5\nInfected files: 1\n"
    ambiguous = cut.replace("Infected files: 1", "Infected files: 2") + f"{MARK}1\n"
    ctx = _FakeCtx(None, {"--file-list": clean})
    ctx.settings.get = mock.AsyncMock(return_value={"auto_quarantine": False})
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        ctx._sm = async_sessionmaker(engine, expire_on_commit=False)
        defender = Defender(ctx)
        results = []
        for out in ((cut, ambiguous) if with_abort_note else (clean, cut)):
            ctx.outputs["--file-list"] = out
            [scan_id] = await defender.start_scans(
                await defender.target_hosts(), "watch", paths=None, trigger="manual", wait=True,
            )
            [finding] = await defender.list_findings()
            assert finding["path"] == "/tmp/evil.sh" and finding["status"] == "detected"
            assert finding["scan_id"] == scan_id
            results.append(finding)
        first, second = results
        assert first["id"] == second["id"]
        if with_abort_note:
            assert ABORTED_NOTE in first["note"]
            assert "Grund ist unbekannt" in first["note"]
            assert "nicht gesichert" in first["note"]
            assert UNRELIABLE_NOTE not in first["note"]
            assert UNRELIABLE_NOTE in second["note"]
        else:
            assert first["note"] is None
        assert second["note"].count(ABORTED_NOTE) == 1
        assert "Grund ist unbekannt" in second["note"]
        assert not any("confirm_finding" in command for command in ctx.commands)
    finally:
        await engine.dispose()


@pytest.mark.parametrize("previous_note", [
    "Quarantäne fehlgeschlagen: Zugriff verweigert.",
    "Nicht automatisch verschoben: Keine Berechtigung.",
])
def test_an_unclear_refind_keeps_previous_notes_and_adds_the_path_warning(previous_note):
    from nodvard_deck_ext_shield.defender import (
        UNRELIABLE_NOTE,
        _with_unclear_refind_warning,
    )

    note = _with_unclear_refind_warning(previous_note, UNRELIABLE_NOTE)
    assert note == f"{UNRELIABLE_NOTE}\n\n{previous_note}"
    assert _with_unclear_refind_warning(note, UNRELIABLE_NOTE) == note


def test_the_realtime_hint_stays_the_note_while_an_abort_wins():
    from nodvard_deck_ext_shield import antivirus as av
    from nodvard_deck_ext_shield.defender import REALTIME_UNCHECKED, UNRELIABLE_NOTE, _unsure_note

    assert _unsure_note(av.ScanResult("infected", hint=REALTIME_UNCHECKED)) == REALTIME_UNCHECKED
    assert _unsure_note(av.ScanResult("infected")) == UNRELIABLE_NOTE
    note = _unsure_note(av.ScanResult("infected", hint="x", aborted=True))
    assert "abgebrochen" in note and "Grund ist unbekannt" in note and "nicht gesichert" in note


# --- Grund eines Fehlers und Code 2 ohne gepruefte Datei -----------------------------------------------------------
# Ausgaben von clamscan 1.0.5 und 1.5.4 (Ubuntu 24.04, `clamscan -i --stdout`, Pfade gekuerzt). Die Zusammenfassung von
# 0.103 sieht aus wie die von 1.0 ("Data scanned: 0.00 MB"), ab 1.5 stehen Bytes da ("0 B").


def _summary(scanned: int, *, infected: int = 0, errors: int = 0, version: str = "1.0.5") -> str:
    """Die Zusammenfassung von clamscan, Zeile fuer Zeile wie das Original (inklusive Leerzeile davor)."""
    data = "Data scanned: 0.00 MB\nData read: 0.00 MB (ratio 0.00:1)\n" if version < "1.5" else (
        "Data scanned: 0 B\nData read: 0 B (ratio 0.00:1)\n")
    return (
        "\n----------- SCAN SUMMARY -----------\nKnown viruses: 8701234\n"
        f"Engine version: {version}\nScanned directories: 0\nScanned files: {scanned}\nInfected files: {infected}\n"
        + (f"Total errors: {errors}\n" if errors else "")
        + data + "Time: 0.004 sec (0 m 0 s)\nStart Date: 2026:10:02 10:10:28\nEnd Date:   2026:10:02 10:10:31\n"
    )


def _vanished(*paths: str) -> str:
    """clamscan, Eintrag der --file-list gibt es nicht mehr: perror, dann die Warnung (beide Versionen gleich)."""
    return "".join(f"{p}: No such file or directory\nWARNING: {p}: Can't access file\n" for p in paths)


@pytest.mark.parametrize("version", ["1.0.5", "1.5.4"])
def test_code_2_with_nothing_scanned_because_every_new_file_vanished_is_clean(version):
    """Der Waechter fand zwei neue Dateien in /tmp, beim Scan waren beide weg: "Scanned files: 0", Code 2. Es gab nichts mehr
    zu pruefen -- frueher stand trotzdem "Scan fehlgeschlagen" da. Die Meldungen bleiben sichtbar."""
    out = _vanished("/tmp/a.tmp", "/tmp/b.tmp") + _summary(0, version=version) + f"{MARK}2\n"
    res = av.parse_scan_output(out, MARK, roots=["/tmp", "/home"])
    assert (res.status, res.files_scanned, res.error) == ("clean", 0, None)
    assert res.errors == ["WARNING: /tmp/a.tmp: Can't access file", "WARNING: /tmp/b.tmp: Can't access file"]


@pytest.mark.parametrize("message", [
    "WARNING: /tmp/sock: Not supported file type",  # die Datei ist inzwischen eine Pipe oder ein Socket
    "WARNING: Can't open file /tmp/a.tmp: No such file or directory",  # verschwand zwischen Pruefung und Oeffnen
])
def test_other_messages_about_a_file_that_is_gone_count_as_nothing_left(message):
    errors = 1 if "Can't open" in message else 0  # nur das zaehlt clamscan bei "Total errors" mit
    out = f"{message}\n" + _summary(0, errors=errors) + f"{MARK}2\n"
    assert av.parse_scan_output(out, MARK, roots=["/tmp"]).status == "clean"


@pytest.mark.parametrize(("out", "reason"), [
    # Datei ohne Leserecht (Lauf ohne root): Sie ist noch da und wurde nicht geprueft.
    ("WARNING: Can't open file /tmp/x.txt: Permission denied\n" + _summary(0, errors=1),
     "WARNING: Can't open file /tmp/x.txt: Permission denied"),
    # Verschwundene und unlesbare Datei: der Grund ist die unlesbare, nicht die verschwundene.
    (_vanished("/tmp/a.tmp") + "WARNING: Can't open file /tmp/x.txt: Permission denied\n" + _summary(0, errors=1),
     "WARNING: Can't open file /tmp/x.txt: Permission denied"),
    # Eine eingetragene Wurzel fehlt (Tippfehler im Pfad eines eigenen Scans).
    (_vanished("/srv/daten") + _summary(0), "WARNING: /srv/daten: Can't access file"),
    # Nicht lesbarer Ordner: mit -i schreibt clamscan dazu gar nichts, nur "Total errors: 1".
    (_summary(0, errors=1),
     "ClamAV endete mit Code 2. Laut Zusammenfassung konnte es 1 Datei(en) oder Ordner nicht lesen, oft fehlen dafür die Rechte."),
    # Datenbank nicht ladbar: auch dann schreibt clamscan eine Zusammenfassung mit "Scanned files: 0".
    ("LibClamAV Error: cli_loaddbdir: No supported database files found in /var/lib/clamav\n"
     "ERROR: Can't open file or directory\n" + _summary(0, version="1.5.4"),
     "LibClamAV Error: cli_loaddbdir: No supported database files found in /var/lib/clamav"),
    ("ERROR: ClamAV CA certificates directory is missing: /etc/clamav/certs\nLibClamAV Error: Failed to create a new "
     "code-signature verifier\nERROR: Broken or not a CVD file\n" + _summary(0, version="1.5.4"),
     "ERROR: ClamAV CA certificates directory is missing: /etc/clamav/certs"),
    # Datenbank kaputt, ohne Zusammenfassung (aeltere Versionen, abgebrochener Start).
    ("LibClamAV Error: cl_load(): Can't load main.cvd\nERROR: Can't open file or directory\n",
     "LibClamAV Error: cl_load(): Can't load main.cvd"),
])
def test_code_2_without_a_checked_file_stays_an_error_with_a_readable_reason(out, reason):
    res = av.parse_scan_output(out + f"{MARK}2\n", MARK, roots=["/tmp", "/srv/daten"])
    assert res.status == "error", res
    assert res.error.startswith(f"Scan fehlgeschlagen: {reason}"), res.error
    assert "End Date" not in res.error and "Start Date" not in res.error


def test_nothing_left_needs_the_scanned_roots():
    """Ohne Wurzeln laesst sich "Wurzel fehlt" nicht von "Datei verschwunden" unterscheiden: dann nie sauber."""
    out = _vanished("/tmp/a.tmp") + _summary(0) + f"{MARK}2\n"
    assert av.parse_scan_output(out, MARK).status == "error"
    assert av.parse_scan_output(out, MARK, roots=["/tmp"]).status == "clean"


def test_nothing_left_never_trusts_a_message_outside_the_roots_or_with_unusual_names():
    out = _vanished("/etc/shadow") + _summary(0) + f"{MARK}2\n"
    assert av.parse_scan_output(out, MARK, roots=["/tmp"]).error == av.AMBIGUOUS_OUTPUT_MESSAGE
    odd = _vanished("/tmp/a.tmp") + _summary(0) + f"Unusual file names: 1\n{MARK}2\n"
    assert av.parse_scan_output(odd, MARK, roots=["/tmp"]).status == "error"


@pytest.mark.parametrize("rc", [2, 40, 50])
@pytest.mark.parametrize("version", ["1.0.5", "1.5.4"])
def test_the_reason_is_never_a_line_of_the_summary(rc, version):
    """"Scan fehlgeschlagen: End Date: 2026:10:02 10:10:31": Ohne ERROR-Zeile galt die letzte Zeile als Grund, und bei
    clamscan ist das immer das Ende der Zusammenfassung."""
    for scanned in (0, 7):
        res = av.parse_scan_output(_summary(scanned, version=version) + f"{MARK}{rc}\n", MARK, roots=["/tmp"])
        if rc == 2 and scanned:
            assert res.status == "clean"  # wie bisher: Code 2 mit gepruefter Datei
            continue
        assert res.error == f"Scan fehlgeschlagen: ClamAV endete mit Code {rc} ohne Fehlermeldung.", res.error


def test_the_reason_skips_the_summary_and_the_own_lines_of_the_command():
    out = f"@@scan-roots-0123456789abcdef=/tmp\nclamscan: Speicherzugriffsfehler\n{_summary(0)}Skipped files: 3\n{MARK}2\n"
    res = av.parse_scan_output(out, MARK)
    assert res.error == "Scan fehlgeschlagen: clamscan: Speicherzugriffsfehler"
    # Eine Warnung ohne Text (nur Sternchen) ist kein Grund, die mit Text schon.
    stars = "LibClamAV Warning: ****************************************\n"
    old = stars + "LibClamAV Warning: ***  The virus database is older than 7 days!  ***\n" + stars
    assert av.parse_scan_output(old + _summary(0) + f"{MARK}2\n", MARK).error == (
        "Scan fehlgeschlagen: LibClamAV Warning: ***  The virus database is older than 7 days!  ***")


def test_a_code_without_any_output_names_the_code():
    for rc in (2, 3, 137):
        res = av.parse_scan_output(f"{MARK}{rc}\n", MARK)
        assert res.error == f"Scan fehlgeschlagen: ClamAV endete mit Code {rc} ohne Fehlermeldung."


def test_code_1_with_a_summary_but_no_readable_finding_is_still_a_finding():
    res = av.parse_scan_output(_summary(4) + f"{MARK}1\n", MARK, roots=["/tmp"])
    assert (res.status, res.infected, res.error) == ("infected", 1, None)


def test_the_clamd_path_is_unchanged():
    """Im clamd-Modus schreibt die Shell selbst "Scanned files: N" (die Zahl der Liste), eine Zeile "Infected files:" gibt es
    nicht: Code 2 mit verschwundenen Dateien bleibt sauber, ein Fehler ohne gepruefte Datei bleibt ein Fehler."""
    clamd = f"ERROR: Can't access file /tmp/a.tmp\nScanned files: 2\n{MARK}2\n"
    assert av.parse_scan_output(clamd, MARK, roots=["/tmp"]).status == "clean"
    broken = f"ERROR: Can't access file /tmp/a.tmp\n{MARK}2\n"
    res = av.parse_scan_output(broken, MARK, roots=["/tmp"])
    assert (res.status, res.error) == ("error", "Scan fehlgeschlagen: ERROR: Can't access file /tmp/a.tmp")


@pytest.mark.parametrize("reason", [
    "Input/output error",  # sterbende Platte, Netzlaufwerk "soft" eingehaengt (clamscan 1.0.5, lstat lieferte EIO)
    "Remote I/O error",
    "Permission denied",
    "Too many levels of symbolic links",
    None,  # die Zeile mit dem Grund fehlt ganz
])
def test_cant_access_file_counts_as_vanished_only_when_clamscan_says_so_right_before(reason):
    """"WARNING: <Pfad>: Can't access file" nennt keinen Grund, den schreibt clamscan in die Zeile davor. Nur "No such file or
    directory" (oder "Not a directory") heisst "verschwunden". Eine Datei mit Ein-/Ausgabefehler ist noch da und wurde nicht
    geprueft: Der Lauf mit 0 Dateien darf dann nie "sauber" heissen, sonst prueft der Waechter sie nie (sein Fenster wandert
    weiter)."""
    before = f"/tmp/a.bin: {reason}\n" if reason else ""
    out = before + "WARNING: /tmp/a.bin: Can't access file\n" + _summary(0) + f"{MARK}2\n"
    res = av.parse_scan_output(out, MARK, roots=["/tmp"])
    expected = f"/tmp/a.bin: {reason}" if reason else "WARNING: /tmp/a.bin: Can't access file"
    assert (res.status, res.error) == ("error", f"Scan fehlgeschlagen: {expected}"), res
    # Daneben eine wirklich verschwundene Datei: aendert nichts, der Grund bleibt die nicht gepruefte.
    res = av.parse_scan_output(_vanished("/tmp/x.tmp") + out, MARK, roots=["/tmp"])
    assert (res.status, res.error) == ("error", f"Scan fehlgeschlagen: {expected}"), res


def test_the_reason_before_cant_access_file_must_belong_to_the_same_path():
    out = "/tmp/a.tmp: No such file or directory\nWARNING: /tmp/b.tmp: Can't access file\n" + _summary(0) + f"{MARK}2\n"
    assert av.parse_scan_output(out, MARK, roots=["/tmp"]).status == "error"
    # Zwei Gruende fuer denselben Pfad, einer davon nicht "verschwunden": nie sauber.
    out = ("/tmp/a.tmp: Input/output error\n" + _vanished("/tmp/a.tmp")) + _summary(0) + f"{MARK}2\n"
    res = av.parse_scan_output(out, MARK, roots=["/tmp"])
    assert (res.status, res.error) == ("error", "Scan fehlgeschlagen: /tmp/a.tmp: Input/output error")


_STARS = "LibClamAV Warning: **************************************************\n"
# Die Warnung von libclamav 1.0 zu einer alten Datenbank (freshclam in der Abkuehlpause): Sie kommt beim Laden der Datenbank,
# also immer vor allen Meldungen zu einzelnen Dateien.
_OLD_DATABASE = (
    _STARS + "LibClamAV Warning: ***  The virus database is older than 7 days!  ***\n"
    "LibClamAV Warning: ***   Please update it as soon as possible.    ***\n" + _STARS
)

_UNREAD_ONE = "ClamAV endete mit Code 2. Laut Zusammenfassung konnte es 1 Datei(en) oder Ordner nicht lesen, oft fehlen dafür die Rechte."


@pytest.mark.parametrize(("lines", "errors", "reason"), [
    ("WARNING: Can't open file /tmp/x: Permission denied\n", 1, "WARNING: Can't open file /tmp/x: Permission denied"),
    # Lauf ohne root, nicht lesbarer Ordner: mit -i nur "Total errors: 1".
    ("", 1, _UNREAD_ONE),
    # Verschwundene Datei (zaehlt bei "Total errors" nicht mit) und ein nicht lesbarer Ordner: der Ordner ist der Grund.
    (_vanished("/tmp/a.tmp"), 1, _UNREAD_ONE),
    # Eine eingetragene Wurzel fehlt.
    (_vanished("/srv/daten"), 0, "WARNING: /srv/daten: Can't access file"),
])
def test_the_warning_about_an_old_database_never_hides_the_real_cause(lines, errors, reason):
    out = _OLD_DATABASE + lines + _summary(0, errors=errors) + f"{MARK}2\n"
    res = av.parse_scan_output(out, MARK, roots=["/tmp", "/srv/daten"])
    assert (res.status, res.error) == ("error", f"Scan fehlgeschlagen: {reason}"), res


def test_a_warning_made_only_of_stars_is_never_the_reason():
    for out in (_STARS + _summary(0), _STARS):
        res = av.parse_scan_output(out + f"{MARK}2\n", MARK, roots=["/tmp"])
        assert res.error == "Scan fehlgeschlagen: ClamAV endete mit Code 2 ohne Fehlermeldung.", res.error


# --- Sperre je Server und Zeitlimit auf dem Server (guard_command), mit echter Shell ----------------------------------

_INNER = f"echo los; touch \"$RAN\"; echo \"{MARK}0\""


def _guard_env(tmp_path: Path, *, drop: tuple[str, ...] = (), fake: dict[str, str] | None = None) -> dict[str, str]:
    """PATH nur aus Verknuepfungen auf die noetigen Programme (ohne die in `drop`, dafuer die Attrappen in `fake`), HOME und RAN
    (die Datei, die der innere Befehl anlegt) im Testordner."""
    bin_dir = tmp_path / "gbin"
    bin_dir.mkdir(exist_ok=True)
    # uname, tr und cut braucht der Name der Sperrdatei ohne root (Rechnername und machine-id).
    for tool in ("sh", "id", "mkdir", "stat", "touch", "sleep", "flock", "timeout", "cat", "uname", "tr", "cut"):
        real = shutil.which(tool)
        if tool not in drop and real and not (bin_dir / tool).exists():
            (bin_dir / tool).symlink_to(real)
    for tool, body in (fake or {}).items():
        # Erst die Verknuepfung weg: sonst schriebe write_text durch sie hindurch in das echte Programm.
        (bin_dir / tool).unlink(missing_ok=True)
        (bin_dir / tool).write_text("#!/bin/sh\n" + body)
        (bin_dir / tool).chmod(0o755)
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    return {"PATH": str(bin_dir), "HOME": str(home), "RAN": str(tmp_path / "ran")}


def _lock_dir(tmp_path: Path) -> Path:
    """Wo der Befehl die Sperre anlegt: als root im Ordner aus `root_dir`, sonst im Heimatordner."""
    return tmp_path / "run" / "nodvard-shield" if os.geteuid() == 0 else tmp_path / "home" / av.LOCK_DIR_USER


def _lock_files(tmp_path: Path) -> list[Path]:
    """Die angelegten Sperrdateien: als root `scan.lock`, sonst `scan-<Rechnername>-<machine-id>.lock`."""
    lock_dir = _lock_dir(tmp_path)
    if not lock_dir.is_dir():
        return []
    if os.geteuid() == 0:
        return [p for p in [lock_dir / av.LOCK_FILE] if p.exists()]
    return sorted(lock_dir.glob("scan-*.lock"))


def _lock_file(tmp_path: Path) -> Path:
    files = _lock_files(tmp_path)
    assert len(files) == 1, files
    return files[0]


def _guarded(tmp_path: Path, inner: str = _INNER, *, wait_s: int | None = None, limit_s: int = 300, env=None,
             root_dir: Path | None = None) -> tuple[subprocess.CompletedProcess, float]:
    import time

    (tmp_path / "run").mkdir(exist_ok=True)
    cmd = av.guard_command(inner, mark=MARK, limit_s=limit_s, wait_s=wait_s,
                           root_dir=str(root_dir or tmp_path / "run" / "nodvard-shield"))
    started = time.monotonic()
    out = subprocess.run(["/bin/sh", "-c", cmd], capture_output=True, text=True, env=env or _guard_env(tmp_path),
                         timeout=120, check=False)
    return out, time.monotonic() - started


needs_lock_tools = pytest.mark.skipif(
    sys.platform == "win32" or not shutil.which("flock") or not shutil.which("timeout")
    or "util-linux" not in subprocess.run(["flock", "--version"], capture_output=True, text=True, check=False).stdout
    or "coreutils" not in subprocess.run(["timeout", "--version"], capture_output=True, text=True, check=False).stdout,
    reason="braucht eine POSIX-Shell mit flock (util-linux) und timeout (coreutils)",
)


@needs_lock_tools
def test_the_guard_runs_the_command_unchanged_and_creates_a_private_lock(tmp_path):
    out, _ = _guarded(tmp_path)
    assert (out.stdout, out.stderr) == (f"los\n{MARK}0\n", ""), out
    assert (tmp_path / "ran").exists()
    lock_dir = _lock_dir(tmp_path)
    assert _lock_file(tmp_path).is_file()
    assert (lock_dir.stat().st_mode & 0o7777, lock_dir.stat().st_uid) == (0o700, os.geteuid())
    assert match_deny_patterns(av.as_root(av.guard_command(_INNER, mark=MARK, limit_s=300))) is None


@needs_lock_tools
def test_a_busy_server_skips_the_watch_and_never_starts_the_command(tmp_path):
    import fcntl

    _guarded(tmp_path)  # legt Ordner und Datei an
    (tmp_path / "ran").unlink()
    with open(_lock_file(tmp_path), "a") as held:
        fcntl.flock(held, fcntl.LOCK_EX)  # dieselbe Art Sperre wie flock(1): ein anderer Lauf haelt sie
        out, took = _guarded(tmp_path)
        assert out.stdout == "@@scan-busy-0123456789abcdef\n" and took < 5, out
        assert not (tmp_path / "ran").exists()
        res = av.parse_scan_output(out.stdout, MARK, roots=["/tmp"])
        assert (res.status, res.busy, res.error) == ("error", True, av.BUSY_MESSAGE)
        # Ein Scan wartet: bis zu `wait_s` Sekunden, dann gibt er ebenso auf.
        out, took = _guarded(tmp_path, wait_s=2)
        assert out.stdout == "@@scan-busy-0123456789abcdef\n" and 1.5 < took < 10, (out, took)
    out, _ = _guarded(tmp_path)  # wieder frei
    assert out.stdout == f"los\n{MARK}0\n" and (tmp_path / "ran").exists()


@needs_lock_tools
def test_a_waiting_scan_starts_as_soon_as_the_lock_is_free(tmp_path):
    _guarded(tmp_path)
    lock = _lock_file(tmp_path)
    holder = subprocess.Popen(["flock", str(lock), "sleep", "2"])
    try:
        import time

        time.sleep(0.5)
        out, took = _guarded(tmp_path, wait_s=30)
        assert out.stdout == f"los\n{MARK}0\n" and 1 < took < 10, (out, took)
    finally:
        holder.wait(timeout=10)


@needs_lock_tools
@pytest.mark.parametrize("missing", ["absent", "busybox"])
def test_without_flock_from_util_linux_the_command_runs_without_a_lock(tmp_path, missing):
    """BusyBox, alte Systeme, NAS: ohne `flock` (oder mit einem ohne `-w`) laeuft der Scan wie bisher, nie scheitert er."""
    fake = {"flock": "echo 'BusyBox v1.36.1 multi-call binary.' >&2; echo 'Usage: flock [-sxun] FD' >&2; exit 1\n"}
    env = _guard_env(tmp_path, drop=("flock",), fake=fake if missing == "busybox" else None)
    out, _ = _guarded(tmp_path, env=env)
    assert (out.stdout, out.stderr) == (f"los\n{MARK}0\n", ""), out
    assert _lock_files(tmp_path) == []


@needs_lock_tools
def test_a_flock_that_fails_for_another_reason_does_not_stop_the_scan(tmp_path):
    """Endet flock nicht mit "belegt" (Code 1), z. B. auf einem Dateisystem ohne Sperren, laeuft der Scan ohne Sperre."""
    fake = {"flock": 'case "$1" in --version) echo "flock from util-linux 2.38.1";; *) exit 71;; esac\n'}
    out, _ = _guarded(tmp_path, env=_guard_env(tmp_path, drop=("flock",), fake=fake))
    assert out.stdout == f"los\n{MARK}0\n", out


@needs_lock_tools
def test_without_timeout_from_coreutils_the_command_runs_without_a_limit(tmp_path):
    for name in ("a", "b", "c"):
        (tmp_path / name).mkdir()
    busybox = {"timeout": "echo 'BusyBox v1.36.1 multi-call binary.' >&2; exit 1\n"}
    # Sehr alte coreutils ohne `-k`: Ein Aufruf damit startet den Befehl gar nicht (Code 125), also lieber ohne Zeitlimit.
    old = {"timeout": 'case "$1" in --version) echo "timeout (GNU coreutils) 7.4";; *) echo "invalid option -- k" >&2; exit 125;; esac\n'}
    for env in (_guard_env(tmp_path / "a", drop=("timeout",)), _guard_env(tmp_path / "b", drop=("timeout",), fake=busybox),
                _guard_env(tmp_path / "c", drop=("timeout",), fake=old)):
        out, _ = _guarded(tmp_path, f"sleep 3; echo \"{MARK}0\"", limit_s=4, env=env)
        assert out.stdout == f"{MARK}0\n", out  # das Zeitlimit (2 Sekunden) greift nicht, der Lauf kommt durch


@needs_lock_tools
def test_the_server_stops_a_run_that_takes_too_long_and_says_so(tmp_path):
    """Ein haengender Lauf wird auf dem Server beendet (samt Kindprozessen), bevor das Dashboard aufgibt, und haelt die
    Sperre danach nicht mehr."""
    out, took = _guarded(tmp_path, f"echo los; sleep 60; echo \"{MARK}0\"", limit_s=4)
    assert out.stdout == "los\n@@scan-timeout-0123456789abcdef\n" and took < 10, (out, took)
    res = av.parse_scan_output(out.stdout, MARK, roots=["/tmp"], limit_s=300)
    assert (res.status, res.timed_out) == ("error", True)
    assert res.error == (
        "Zeitüberschreitung: Der Scan hat zu lange gebraucht und wurde nach etwa 5 Minuten auf dem Server beendet. "
        + av.SCAN_TIMEOUT_HELP
    )
    out, _ = _guarded(tmp_path, wait_s=1)  # die Sperre ist wieder frei
    assert out.stdout == f"los\n{MARK}0\n", out


@needs_lock_tools
def test_a_run_that_ignores_term_is_killed_and_still_reported_as_too_long(tmp_path, monkeypatch):
    import select
    import signal

    # GNU timeout erhält sonst SIGALRM nach zwei Sekunden und noch einmal eine Sekunde später.
    # Unter Last kann schon der Start länger dauern. Beide Alarme erst nach der jeweiligen
    # Bestätigung senden: Der Trap ist bereit, dann hat der Scan TERM tatsächlich überlebt.
    monkeypatch.setattr(av, "server_timeout_s", lambda limit_s: 3600)
    monkeypatch.setattr(av, "KILL_AFTER_S", 300)
    inner = 'trap \'echo term\' TERM; echo ready "$PPID" "$$"; while :; do read -r ignored; done'
    (tmp_path / "run").mkdir()
    command = av.guard_command(inner, mark=MARK, limit_s=4, root_dir=str(tmp_path / "run" / "nodvard-shield"))
    with subprocess.Popen(
        ["/bin/sh", "-c", command], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, env=_guard_env(tmp_path), start_new_session=True,
    ) as run:
        finished = False
        timeout_pid = None
        try:
            assert select.select([run.stdout], [], [], 30)[0], "Der Scan meldet sich nicht bereit."
            ready, timeout_pid, scan_pid = run.stdout.readline().split()
            assert ready == "ready" and int(timeout_pid) != run.pid
            os.kill(int(timeout_pid), signal.SIGALRM)
            assert select.select([run.stdout], [], [], 30)[0], "Der Scan bestätigt TERM nicht."
            assert run.stdout.readline() == "term\n"
            os.kill(int(scan_pid), 0)  # TERM hat den Scan nicht beendet.
            os.kill(int(timeout_pid), signal.SIGALRM)
            stdout, stderr = run.communicate(timeout=30)
            finished = True
        finally:
            if not finished:
                # timeout hat eine eigene Prozessgruppe, die äußere Shell eine weitere.
                for group in (timeout_pid, run.pid):
                    if group is not None:
                        try:
                            os.killpg(int(group), signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                run.communicate(timeout=30)

    assert run.returncode == 0 and stdout == "@@scan-timeout-0123456789abcdef\n", (stdout, stderr)
    assert av.parse_scan_output(stdout, MARK).timed_out
    out, _ = _guarded(tmp_path)  # KILL hat auch die Scansperre freigegeben.
    assert out.stdout == f"los\n{MARK}0\n", out


@needs_lock_tools
def test_the_lock_folder_is_never_one_someone_else_prepared(tmp_path):
    """Ein Ordner, der eine Verknuepfung ist oder andere Rechte hat (vorher angelegt), wird nie benutzt -- weder fuer die
    Datei noch fuer die Sperre. Der Scan laeuft dann ohne Sperre."""
    target = tmp_path / "anderswo"
    target.mkdir(mode=0o700)
    run = tmp_path / "run"
    run.mkdir()
    (run / "nodvard-shield").symlink_to(target)
    home_link = tmp_path / "home" / av.LOCK_DIR_USER
    (tmp_path / "home").mkdir()
    home_link.symlink_to(target)
    out, _ = _guarded(tmp_path)
    assert out.stdout == f"los\n{MARK}0\n" and list(target.iterdir()) == [], out
    for link in (run / "nodvard-shield", home_link):
        link.unlink()
        link.mkdir(mode=0o755)
        link.chmod(0o755)
    out, _ = _guarded(tmp_path)
    assert out.stdout == f"los\n{MARK}0\n" and _lock_files(tmp_path) == [], out


@needs_lock_tools
@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0,
                    reason="der Name mit Rechnername und machine-id gilt nur ohne root")
def test_without_uname_tr_or_cut_the_output_stays_clean(tmp_path):
    """Sehr kleine Systeme ohne `uname`, `tr` oder `cut`: keine Meldung "not found" in der Ausgabe des Scans, die Sperre gilt
    trotzdem (mit kurzem Namen)."""
    env = _guard_env(tmp_path, drop=("uname", "tr", "cut"))
    out, _ = _guarded(tmp_path, env=env)
    assert (out.stdout, out.stderr) == (f"los\n{MARK}0\n", ""), out
    assert [p.name for p in _lock_files(tmp_path)] == ["scan--.lock"]


@needs_lock_tools
def test_without_root_servers_sharing_a_home_folder_never_share_a_lock(tmp_path):
    """Ohne root liegt die Sperre im Heimatordner. Liegt der auf einem Netzlaufwerk (NFS), ist er auf allen Servern derselbe,
    und Linux reicht `flock` an den NFS-Server weiter: Mit einem festen Namen teilten sich alle Server eine Sperre, und der
    Waechter setzte ueberall aus, sobald irgendwo ein Scan lief. Der Name traegt deshalb Rechnername und machine-id."""
    import fcntl

    real_cat = shutil.which("cat")
    home = tmp_path / "home"

    def server(name: str, node: str, machine_id: str) -> dict[str, str]:
        # Ein normaler Benutzer (uid 4242) auf dem Rechner `node`; `stat` meldet dessen Ordner als seinen (700).
        fake = {
            "id": 'case "$1" in -u) echo 4242;; *) echo "uid=4242";; esac\n',
            "stat": "echo 4242:700\n",
            "uname": f"echo '{node}'\n",
            "cat": f'case "$1" in /etc/machine-id) echo {machine_id};; *) exec {real_cat} "$@";; esac\n',
        }
        env = _guard_env(tmp_path / name, drop=("id", "stat", "cat"), fake=fake)
        return {**env, "HOME": str(home)}

    home.mkdir()
    for name in ("a", "b"):
        (tmp_path / name).mkdir()
    one = server("a", "pve1 /../x", "0123456789abcdef0123456789abcdef")
    two = server("b", "pve2", "fedcba9876543210fedcba9876543210")
    for env in (one, two):
        out, _ = _guarded(tmp_path, env=env)
        assert out.stdout == f"los\n{MARK}0\n", out
    first = home / av.LOCK_DIR_USER / "scan-pve1..x-0123456789abcdef0123456789abcdef.lock"
    second = home / av.LOCK_DIR_USER / "scan-pve2-fedcba9876543210fedcba9876543210.lock"
    assert sorted((home / av.LOCK_DIR_USER).iterdir()) == [first, second]
    with open(first, "a") as held:
        fcntl.flock(held, fcntl.LOCK_EX)  # auf dem ersten Server laeuft ein Scan
        out, _ = _guarded(tmp_path, env=two)
        assert out.stdout == f"los\n{MARK}0\n", out  # der Waechter auf dem zweiten laeuft trotzdem
        out, _ = _guarded(tmp_path, env=one)
        assert out.stdout == "@@scan-busy-0123456789abcdef\n", out


@needs_lock_tools
@pytest.mark.parametrize("clamd", [False, True], ids=["clamscan", "clamdscan"])
def test_the_watch_under_the_guard_gives_the_same_result_as_before(tmp_path, clamd):
    """Der ganze Waechter-Befehl (echte Shell, ClamAV-Attrappe) unter der Sperre: dieselbe Ausgabe, dieselbe Auswertung."""
    watched = tmp_path / "watched"
    watched.mkdir()
    (watched / "evil.sh").write_text("EICAR")
    (watched / "ok.txt").write_text("hallo")
    _clamav_like(tmp_path, clamd=clamd)
    mark = av.new_rc_mark()
    cmd = av.build_watch_command([str(watched)], minutes=5, use_clamd=clamd, mark=mark)
    plain = _run_raw(tmp_path, cmd)
    guarded = _run_raw(tmp_path, av.guard_command(cmd, mark=mark, limit_s=300, root_dir=str(tmp_path / "lock")))
    assert guarded == plain
    res = av.parse_scan_output(guarded, mark, roots=[str(watched)])
    assert (res.status, res.findings, res.unreliable) == ("infected", [(str(watched / "evil.sh"), EICAR)], False)


@needs_lock_tools
@pytest.mark.needs_root
@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() != 0 or not shutil.which("setpriv"),
                    reason="braucht root und setpriv, um als normaler Benutzer zu laufen")
def test_without_root_the_lock_lives_in_the_home_folder_of_the_user():
    """Ohne root und ohne sudo laeuft der Scan als normaler Benutzer: die Sperre liegt dann in dessen Heimatordner, nie in
    /run oder einem Ordner, den andere beschreiben koennen."""
    nobody = 65534
    base = Path(tempfile.mkdtemp(prefix="nodvard-guard-"))
    try:
        base.chmod(0o755)
        home = base / "home"
        home.mkdir()
        os.chown(home, nobody, nobody)
        cmd = av.guard_command(f"echo los; echo \"{MARK}0\"", mark=MARK, limit_s=300, root_dir=str(base / "root-only"))
        out = subprocess.run(
            ["setpriv", f"--reuid={nobody}", f"--regid={nobody}", "--clear-groups", "/bin/sh", "-c", cmd],
            capture_output=True, text=True, env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(home)},
            timeout=60, check=False,
        )
        assert out.stdout == f"los\n{MARK}0\n", out
        lock_dir = home / av.LOCK_DIR_USER
        assert (lock_dir.stat().st_uid, lock_dir.stat().st_mode & 0o7777) == (nobody, 0o700)
        node = re.sub(r"[^A-Za-z0-9._-]", "", os.uname().nodename)[:64]
        try:
            machine_id = re.sub(r"[^0-9a-f]", "", Path("/etc/machine-id").read_text())[:32]
        except OSError:
            machine_id = ""
        assert [p.name for p in lock_dir.iterdir()] == [f"scan-{node}-{machine_id}.lock"]
        assert not (base / "root-only").exists()
    finally:
        shutil.rmtree(base, ignore_errors=True)


# --- Lesbare Gruende bei Ausnahmen (defender._describe) ----------------------------------------------------------------


def test_ssh_errors_keep_their_readable_sentence_even_when_they_are_timeouts():
    """`SshTimeout` ist auch ein `TimeoutError`: frueher wurde daraus "Zeitüberschreitung – der Vorgang hat zu lange
    gebraucht", und "Server nach 10 Sekunden nicht erreichbar" sah aus wie "Scan dauerte zu lange"."""
    from nodvard_deck.core.ssh import SshAuthError, SshTimeout, SshUnreachable
    from nodvard_deck_ext_shield.defender import _describe

    unreachable = "Server antwortet nicht (Zeitüberschreitung bei 192.0.2.10:22). Ist er eingeschaltet und im Netz?"
    assert _describe(SshTimeout(unreachable), timeout_s=300) == unreachable
    assert _describe(SshUnreachable("Kein Weg zum Server (192.0.2.10:22)."), timeout_s=300) == "Kein Weg zum Server (192.0.2.10:22)."
    assert _describe(SshAuthError("Anmeldung abgelehnt.")) == "Anmeldung abgelehnt."


def test_a_real_timeout_names_how_long_the_run_was_allowed_to_take():
    import asyncio

    from nodvard_deck_ext_shield.defender import _describe

    assert _describe(TimeoutError(), timeout_s=300) == (
        "Zeitüberschreitung: Der Vorgang dauerte länger als 5 Minuten und wurde abgebrochen.")
    assert "länger als 4 Stunden" in _describe(asyncio.TimeoutError(), timeout_s=4 * 3600)
    assert "länger als 20 Sekunden" in _describe(TimeoutError(), timeout_s=20)
    assert _describe(TimeoutError()) == "Zeitüberschreitung – der Vorgang hat zu lange gebraucht."  # ohne Angabe wie bisher
    assert [av.duration_text(s) for s in (20, 60, 90, 300, 3600, 5400, 14400)] == [
        "20 Sekunden", "1 Minute", "90 Sekunden", "5 Minuten", "1 Stunde", "90 Minuten", "4 Stunden"]


def test_a_connection_that_breaks_during_the_run_says_so():
    import asyncssh

    from nodvard_deck_ext_shield.defender import _describe

    assert _describe(asyncssh.ConnectionLost("Connection lost")) == "Die Verbindung zum Server ist abgebrochen (Connection lost)."
    assert _describe(BrokenPipeError()) == "Die Verbindung zum Server ist abgebrochen."
    assert _describe(ValueError("kaputt")) == "kaputt"


# --- Defender: Sperre, Zeitlimit und Fenster des Waechters im Ablauf ----------------------------------------------------


class _RaisingCtx(_FakeCtx):
    def __init__(self, sessionmaker, exc):
        super().__init__(sessionmaker, {})
        self.exc = exc

    async def _run(self, host, command, timeout_s=60):
        self.commands.append(command)
        raise self.exc


@pytest.mark.asyncio
@pytest.mark.parametrize(("kind", "limit"), [("watch", "5 Minuten"), ("quick", "1 Stunde"), ("deep", "4 Stunden")])
async def test_a_scan_that_times_out_in_the_dashboard_names_its_limit(kind, limit):
    ctx = _RaisingCtx(None, TimeoutError())
    scans, _ = await _scan_once(ctx, kind)
    message = (f"Zeitüberschreitung: Deck hat nach {limit} aufgehört, auf den Scan zu warten. "
               "Der Scan auf dem Server kann noch laufen.")
    message += f" {av.scan_timeout_help(kind)}"
    assert {s["error"] for s in scans} == {message}


class _EndedCtx(_FakeCtx):
    def __init__(self, sessionmaker, outputs, exit_code):
        super().__init__(sessionmaker, outputs)
        self.exit_code = exit_code

    async def _run(self, host, command, timeout_s=60, **kwargs):
        result = await super()._run(host, command, timeout_s, **kwargs)
        result.exit_code = self.exit_code
        return result


@pytest.mark.asyncio
@pytest.mark.parametrize("exit_code", [-1, 0])
async def test_an_end_mark_cut_after_its_first_digit_is_no_finding(exit_code):
    ctx = _EndedCtx(None, {"clamscan -r": f"Scanned files: 3\n{MARK}1"}, exit_code)
    scans, findings = await _scan_once(ctx)
    if exit_code == 0:
        assert scans[0]["status"] == "infected"
    else:
        assert {s["status"] for s in scans} == {"error"} and not findings and not ctx.notes


@pytest.mark.asyncio
async def test_a_timeout_with_a_cut_end_mark_reports_no_finding(monkeypatch):
    from nodvard_deck.core.ssh import CommandTimeout
    from nodvard_deck_ext_shield import defender as df

    monkeypatch.setattr(df.av, "new_rc_mark", lambda: MARK)
    ctx = _RaisingCtx(None, CommandTimeout(f"Scanned files: 3\n{MARK}1", ""))
    scans, findings = await _scan_once(ctx)
    assert {s["status"] for s in scans} == {"error"} and not findings and not ctx.notes
    assert all(s["error"].startswith("Zeitüberschreitung:") for s in scans)


@pytest.mark.asyncio
async def test_a_scan_on_an_unreachable_server_shows_the_ssh_sentence():
    from nodvard_deck.core.ssh import SshTimeout

    text = "Server antwortet nicht (Zeitüberschreitung bei 192.0.2.10:22). Ist er eingeschaltet und im Netz?"
    ctx = _RaisingCtx(None, SshTimeout(text))
    scans, _ = await _scan_once(ctx, "watch")
    assert [s["error"] for s in scans] == [text, text]


@pytest.mark.asyncio
async def test_every_scan_runs_under_the_lock_with_a_limit_on_the_server():
    ctx = _FakeCtx(None, {"--file-list": f"Scanned files: 0\n{MARK}0\n", "clamscan -r": f"{_summary(3)}{MARK}0\n"})
    await _scan_once(ctx, "watch")
    await _scan_once(ctx, "quick")
    watch, quick = ctx.commands[0], ctx.commands[2]
    assert "flock -n 9" in watch and "timeout -k 15 255" in watch
    assert "flock -w 360 9" in quick and "timeout -k 15 3555" in quick
    assert all(match_deny_patterns(c) is None for c in ctx.commands)


@pytest.mark.asyncio
async def test_a_watch_on_a_busy_server_is_skipped_without_an_error():
    """Lief auf dem Server gerade ein anderer Scan, setzt der Waechter aus: keine Fehlerzeile, keine Meldung."""
    busy = {"--file-list": "@@scan-busy-0123456789abcdef\n"}
    ctx = _HexCtx(None, {})
    rows = await _watch_runs_with(ctx, [("watch", busy), ("watch", busy)])
    assert len(ctx.commands) == 2 and rows == [] and not ctx.notes and not ctx.audits


class _HexCtx(_FakeCtx):
    """Wie `_FakeCtx`, ersetzt aber die Zufallszahl der Test-Marke ueberall (auch in den Zeilen von `guard_command`)."""

    async def _run(self, host, command, timeout_s=60):
        used = re.search(r"@@scan-rc-([0-9a-f]{16})=", command)
        self.commands.append(command)
        for key, out in self.outputs.items():
            if key in command:
                out = out.replace("0123456789abcdef", used.group(1)) if used else out
                return SimpleNamespace(exit_code=0, stdout=out, stderr="", duration_ms=5)
        return SimpleNamespace(exit_code=0, stdout="", stderr="", duration_ms=5)


async def _watch_runs_with(ctx, steps):
    """Wie `_watch_runs`, aber die Attrappe antwortet je Schritt mit eigenen `outputs`."""
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.models import Base

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    ctx._sm = async_sessionmaker(engine, expire_on_commit=False)
    defender = Defender(ctx)
    for kind, outputs in steps:
        ctx.outputs = outputs
        await defender.start_scans([ctx._host], kind, paths=None, trigger="schedule")
        await _wait_idle(defender, ctx._host.id, kind)
    rows = list(reversed(await defender.list_scans(include_watch=True, show_output=True)))
    await engine.dispose()
    return rows


@pytest.mark.asyncio
async def test_a_scan_on_a_busy_server_reports_that_it_did_not_start():
    ctx = _HexCtx(None, {})
    rows = await _watch_runs_with(ctx, [("quick", {"clamscan -r": "@@scan-busy-0123456789abcdef\n"})])
    assert [(r["kind"], r["status"], r["error"]) for r in rows] == [("quick", "error", av.BUSY_MESSAGE)]


@pytest.mark.asyncio
async def test_a_run_stopped_by_the_server_limit_says_how_long_it_was_allowed_to_take():
    ctx = _HexCtx(None, {})
    late = "@@scan-timeout-0123456789abcdef\n"
    rows = await _watch_runs_with(ctx, [
        ("watch", {"--file-list": late}), ("quick", {"clamscan -r": late}), ("deep", {"clamscan -r": late}),
    ])
    assert [r["error"] for r in rows] == [
        "Zeitüberschreitung: Der Scan hat zu lange gebraucht und wurde nach etwa 5 Minuten auf dem Server beendet. "
        + av.scan_timeout_help("watch"),
        "Zeitüberschreitung: Der Scan hat zu lange gebraucht und wurde nach etwa 1 Stunde auf dem Server beendet. "
        + av.SCAN_TIMEOUT_HELP,
        "Zeitüberschreitung: Der Scan hat zu lange gebraucht und wurde nach etwa 4 Stunden auf dem Server beendet. "
        + av.scan_timeout_help("deep"),
    ]


@pytest.mark.asyncio
async def test_a_run_without_an_end_mark_and_without_a_known_reason_says_so():
    ctx = _HexCtx(None, {})
    rows = await _watch_runs_with(ctx, [("quick", {"clamscan -r": "/tmp/a.txt\n"})])
    assert [r["error"] for r in rows] == [av.UNKNOWN_ABORT_MESSAGE]


async def _window_after(previous: list[tuple], *, interval: int = 10) -> int:
    """Minuten (`find -mmin`) des naechsten Waechter-Laufs, wenn vorher Laeufe mit (Status, vor wie vielen Minuten begonnen
    [, Fehlertext]) in der Liste stehen."""
    from datetime import UTC, datetime, timedelta

    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.models import Base, ScanRecord

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    ctx = _FakeCtx(async_sessionmaker(engine, expire_on_commit=False), {"--file-list": f"Scanned files: 0\n{MARK}0\n"})
    ctx._settings = lambda: _async_value({"watch_interval_min": interval})
    ctx.settings = SimpleNamespace(get=ctx._settings)
    async with ctx._sm() as session:
        for n, (status, ago, *error) in enumerate(previous):
            session.add(ScanRecord(id=f"old{n}", host_id="h1", host_name="pi", kind="watch", paths=["/tmp"], trigger="schedule",
                                   status=status, infected=0, started_at=datetime.now(UTC) - timedelta(minutes=ago),
                                   error=error[0] if error else None))
        session.add(ScanRecord(id="q", host_id="h1", host_name="pi", kind="quick", paths=["/tmp"], trigger="schedule",
                               status="clean", infected=0, started_at=datetime.now(UTC) - timedelta(minutes=1)))
        await session.commit()
    defender = Defender(ctx)
    await defender.start_scans([ctx._host], "watch", paths=None, trigger="schedule")
    await _wait_idle(defender, "h1", "watch")
    await engine.dispose()
    return int(re.search(r"-mmin -([0-9]+) ", ctx.commands[-1]).group(1))


@pytest.mark.asyncio
async def test_the_watch_window_reaches_back_to_the_last_run_that_really_ran():
    """Fiel ein Waechter-Lauf aus (Server belegt, grosser Scan), duerfen die Dateien aus seinem Zeitfenster nicht ungeprueft
    bleiben: das Fenster des naechsten Laufs beginnt beim letzten, der wirklich lief."""
    assert await _window_after([]) == 12  # erster Lauf: Intervall plus 2 Minuten, wie bisher
    assert await _window_after([("clean", 10)]) == 12  # der Normalfall bleibt genau wie bisher
    assert await _window_after([("clean", 4)]) == 12  # nie kleiner als Intervall plus 2
    assert await _window_after([("clean", 60), ("clean", 30)]) == 32  # zwei Laeufe fielen aus
    assert await _window_after([("error", 10), ("clean", 40)]) == 12  # ein Lauf mit Fehler lief (kein immer groesseres Fenster)
    assert await _window_after([("clean", 3 * 24 * 60)]) == 6 * 60  # nach einer langen Pause hoechstens 6 Stunden
    assert await _window_after([("clean", 30)], interval=5) == 32


@needs_lock_tools
def test_a_watch_stopped_by_the_limit_leaves_no_temporary_files(tmp_path):
    """Das Zeitlimit beendet den Waechter mitten im Scan: Seine vier Hilfsdateien (Liste, Sonderlauf, Codes, Rest) raeumt er
    trotzdem weg, sie blieben sonst bei jeder Zeitueberschreitung liegen."""
    watched, scratch = tmp_path / "watched", tmp_path / "scratch"
    watched.mkdir()
    scratch.mkdir()
    (watched / "neu.txt").write_text("hallo")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "clamscan").write_text("#!/bin/sh\nsleep 30\n")
    (bin_dir / "clamscan").chmod(0o755)
    real = shutil.which("mktemp")
    (bin_dir / "mktemp").write_text(f"#!/bin/sh\ncase \"$*\" in *-p*) exit 1;; esac\nexec '{real}' \"$@\"\n")
    (bin_dir / "mktemp").chmod(0o755)
    home = tmp_path / "home"  # nie der echte Heimatordner
    home.mkdir()
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}", "TMPDIR": str(scratch),
           "HOME": str(home)}
    mark = av.new_rc_mark()
    cmd = av.guard_command(av.build_watch_command([str(watched)], minutes=5, mark=mark), mark=mark, limit_s=4,
                           root_dir=str(tmp_path / "lock"))
    out = subprocess.run(["/bin/sh", "-c", cmd], capture_output=True, text=True, env=env, timeout=60, check=False)
    assert av.parse_scan_output(out.stdout, mark, roots=[str(watched)]).timed_out, out
    assert list(scratch.iterdir()) == []


@pytest.mark.asyncio
async def test_a_cancelled_waiting_watch_keeps_the_last_scan_window(monkeypatch):
    import asyncio
    from datetime import UTC, datetime

    from sqlalchemy import select

    from nodvard_deck_ext_shield import defender as df
    from nodvard_deck_ext_shield.models import Base, ScanRecord

    now = datetime(2026, 11, 8, 10, 0, tzinfo=UTC)
    monkeypatch.setattr(df, "_now", lambda: now)
    monkeypatch.setattr(df.av, "new_rc_mark", lambda: MARK)
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    ctx = _FakeCtx(async_sessionmaker(engine, expire_on_commit=False), {
        "--file-list": f"Scanned files: 0\n{MARK}0\n",
    })
    defender = df.Defender(ctx)
    hosts = [ctx._host.model_copy(update={"id": f"busy-{i}"}) for i in range(3)] + [ctx._host]
    started = []
    slots_full = asyncio.Event()

    async def scan(host, *args):
        started.append(host.id)
        if len(started) == 3:
            slots_full.set()
        await asyncio.Event().wait()

    try:
        async with ctx.db.session() as session:
            session.add(ScanRecord(
                id="previous", host_id="h1", host_name="pi", kind="watch", paths=["/tmp"], trigger="schedule",
                status="clean", infected=0, started_at=now,
            ))
        now = now.replace(minute=10)
        with mock.patch.object(defender, "_scan_on_host", scan):
            task = asyncio.create_task(defender.start_scans(hosts, "watch", paths=["/tmp"], trigger="schedule", wait=True))
            try:
                await asyncio.wait_for(slots_full.wait(), 5)
                assert started == [host.id for host in hosts[:3]]
                assert defender.is_running("h1", "watch")
                now = now.replace(minute=11)
            finally:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
        async with ctx.db.session() as session:
            row = (await session.execute(select(ScanRecord).where(
                ScanRecord.host_id == "h1", ScanRecord.id != "previous",
            ))).scalar_one()
            assert row.status == "error" and row.error == "Abgebrochen. Der Scan auf dem Server kann noch laufen."
            assert row.started_at == datetime(2026, 11, 8, 10, 10, tzinfo=UTC)
            assert row.finished_at == datetime(2026, 11, 8, 10, 11, tzinfo=UTC)
        assert not ctx.commands
        now = now.replace(minute=20)
        await defender.start_scans([ctx._host], "watch", paths=["/tmp"], trigger="schedule", wait=True)
        assert len(ctx.commands) == 1
        command = ctx.commands[0]
        assert "-mmin -22 " in command and "-cmin -22 " in command
        assert f"watch {MARK} 300 22 " in command
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_rows_without_a_scan_behind_them_do_not_count_for_the_window():
    """Ein Lauf, den ein Neustart des Dashboards abgebrochen hat, lieferte nie ein Ergebnis; die Meldung "Waechter konnte zu lange
    nicht pruefen" ist kein Lauf. Beide verschieben den Anfang des Fensters nicht, die Dateien aus dieser Zeit prueft der
    naechste Lauf mit."""
    from nodvard_deck_ext_shield.defender import (
        SCAN_ABORTED_BY_RESTART,
        WATCH_BLOCKED_MESSAGE,
    )

    assert await _window_after([("clean", 60), ("error", 10, SCAN_ABORTED_BY_RESTART)]) == 62
    assert await _window_after([("clean", 5 * 60), ("error", 10, WATCH_BLOCKED_MESSAGE)]) == 5 * 60 + 2
    assert await _window_after([("clean", 60), ("error", 10, "Scan fehlgeschlagen: kaputt")]) == 12  # ein echter Lauf


async def _busy_watches(previous: list[tuple], *, runs: int = 1, busy_for_min: int | None = None):
    """Waechter-Laeufe auf einem Server, dessen Sperre belegt ist (`@@scan-busy-...`). `previous`: Zeilen (Status, vor wie
    vielen Minuten begonnen[, Fehlertext]); `busy_for_min`: seit so vielen Minuten setzt der Waechter schon aus (im Speicher des
    Defenders). Gibt alle Zeilen (aelteste zuerst), die Minuten (`-mmin`) jedes Laufs und die Attrappe zurueck."""
    from datetime import UTC, datetime, timedelta

    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.models import Base, ScanRecord

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    ctx = _HexCtx(async_sessionmaker(engine, expire_on_commit=False), {"--file-list": "@@scan-busy-0123456789abcdef\n"})
    async with ctx._sm() as session:
        for n, (status, ago, *error) in enumerate(previous):
            session.add(ScanRecord(id=f"old{n}", host_id="h1", host_name="pi", kind="watch", paths=["/tmp"], trigger="schedule",
                                   status=status, infected=0, started_at=datetime.now(UTC) - timedelta(minutes=ago),
                                   error=error[0] if error else None))
        await session.commit()
    defender = Defender(ctx)
    if busy_for_min is not None:
        defender._watch_busy_since["h1"] = datetime.now(UTC) - timedelta(minutes=busy_for_min)
    for _ in range(runs):
        await defender.start_scans([ctx._host], "watch", paths=None, trigger="schedule")
        await _wait_idle(defender, "h1", "watch")
    rows = list(reversed(await defender.list_scans(include_watch=True, show_output=True)))
    await engine.dispose()
    return rows, [int(re.search(r"-mmin -([0-9]+) ", c).group(1)) for c in ctx.commands], ctx


@pytest.mark.asyncio
async def test_a_watch_that_could_not_run_for_hours_says_so_once():
    """Haelt ein haengender Lauf die Sperre dauerhaft (clamscan an einem toten Netzlaufwerk, nicht einmal mit KILL zu beenden),
    setzte der Waechter frueher still fuer immer aus, und ab 6 Stunden fielen Dateien ungeprueft heraus. Jetzt steht dann eine
    Fehlerzeile da, hoechstens eine je 6 Stunden, und das Fenster reicht weiter so weit zurueck wie moeglich."""
    from nodvard_deck_ext_shield.defender import WATCH_BLOCKED_MESSAGE

    rows, minutes, ctx = await _busy_watches([("clean", 7 * 60)], runs=3)
    assert [(r["status"], r["error"]) for r in rows] == [("clean", None), ("error", WATCH_BLOCKED_MESSAGE)]
    assert minutes == [6 * 60] * 3 and not ctx.notes
    assert "seit etwa 6 Stunden" in WATCH_BLOCKED_MESSAGE and "Nexus" not in WATCH_BLOCKED_MESSAGE
    # Nach weiteren 6 Stunden steht die naechste Meldung da, vorher nicht.
    rows, _, _ = await _busy_watches([("clean", 13 * 60), ("error", 7 * 60, WATCH_BLOCKED_MESSAGE)])
    assert [r["error"] for r in rows] == [None, WATCH_BLOCKED_MESSAGE, WATCH_BLOCKED_MESSAGE]
    rows, _, _ = await _busy_watches([("clean", 9 * 60), ("error", 3 * 60, WATCH_BLOCKED_MESSAGE)])
    assert [r["error"] for r in rows] == [None, WATCH_BLOCKED_MESSAGE]


@pytest.mark.asyncio
async def test_a_short_busy_spell_stays_silent_even_without_an_earlier_run():
    from nodvard_deck_ext_shield.defender import WATCH_BLOCKED_MESSAGE

    rows, _, _ = await _busy_watches([("clean", 5 * 60)], runs=2)
    assert [r["error"] for r in rows] == [None]
    rows, _, _ = await _busy_watches([], runs=2, busy_for_min=5 * 60)
    assert rows == []
    # Noch nie eine Zeile auf diesem Server (Waechter gerade eingeschaltet), aber seit 6 Stunden belegt: auch dann sichtbar.
    rows, _, _ = await _busy_watches([], runs=2, busy_for_min=6 * 60)
    assert [(r["status"], r["error"]) for r in rows] == [("error", WATCH_BLOCKED_MESSAGE)]


@pytest.mark.asyncio
async def test_an_ignored_or_restored_finding_is_not_quarantined_again_by_the_next_scan():
    """"Ignorieren" verspricht "Die Datei bleibt, wo sie ist", und Wiederherstellen ist eine freigegebene
    Aktion. Frueher legte der naechste Scan trotzdem einen neuen Fund an, verschob die Datei erneut in
    Quarantaene und schickte einen kritischen Alarm -- jede Nacht aufs Neue."""
    import asyncio

    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.models import Base, FindingRecord
    from sqlalchemy import select

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sm = async_sessionmaker(engine, expire_on_commit=False)
    ctx = _FakeCtx(sm, {"clamscan -r": CLAM_INFECTED, "confirm_finding": "@@mode=755\n"})
    defender = Defender(ctx)

    async def scan() -> str:
        (scan_id,) = await defender.start_scans(await defender.target_hosts(), "quick", paths=None, trigger="manual")
        for _ in range(100):
            await asyncio.sleep(0.02)
            if not defender.is_running("h1", "quick"):
                break
        return scan_id

    await scan()
    first = {f["path"]: f for f in await defender.list_findings()}
    assert {f["status"] for f in first.values()} == {"quarantined"}
    async with sm() as session:
        (await session.get(FindingRecord, first["/tmp/eicar.com"]["id"])).status = "ignored"
        (await session.get(FindingRecord, first["/home/user/x.sh"]["id"])).status = "restored"
        await session.commit()
    moves, notes = sum("confirm_finding" in c for c in ctx.commands), len(ctx.notes)

    second = await scan()
    assert sorted(f["status"] for f in await defender.list_findings()) == ["ignored", "restored"]  # keine neue Zeile
    assert sum("confirm_finding" in c for c in ctx.commands) == moves and len(ctx.notes) == notes  # keine Quarantaene, kein Alarm
    async with sm() as session:
        rows = (await session.execute(select(FindingRecord))).scalars().all()
    assert {r.scan_id for r in rows} == {second}  # nur vermerkt, dass der Scan sie wieder gemeldet hat
    assert [a["detail"]["known"] for a in ctx.audits if a["action"] == "shield.malware_found"][-1] == 2

    # Dieselbe Datei mit einer anderen Signatur ist ein neuer Fund.
    ctx.outputs["clamscan -r"] = CLAM_INFECTED.replace("Unix.Trojan.Mirai-123", "Unix.Trojan.Other-1")
    await scan()
    statuses = sorted((f["path"], f["status"]) for f in await defender.list_findings())
    assert statuses == [("/home/user/x.sh", "quarantined"), ("/home/user/x.sh", "restored"), ("/tmp/eicar.com", "ignored")]
    assert len(ctx.notes) == notes + 1
    assert "1 Fund(e)" in ctx.notes[-1].body and "1 bekannte(r) Fund(e) ausgelassen" in ctx.notes[-1].body
    await engine.dispose()


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine echte POSIX-Shell")
def test_the_watcher_leaves_out_the_excluded_folders_like_the_scan(tmp_path):
    """Die "Ausgenommenen Ordner" galten nur fuer Schnell- und Tiefenscan; der Echtzeit-Waechter pruefte dort weiter.
    Jetzt betritt `find` sie gar nicht. Ein Name mit Glob-Zeichen gilt woertlich, ein aehnlicher Name daneben nicht."""
    watched = tmp_path / "w"
    for rel in ("keep.txt", "media/film.mkv", "media/sub/x.bin", "media2/y.bin", "a[1]/z.bin", "a1/kept.bin", "spiele/s.bin"):
        (watched / rel).parent.mkdir(parents=True, exist_ok=True)
        (watched / rel).write_text("x")
    _raw_name_clamscan(tmp_path / "bin")
    mark = av.new_rc_mark()
    skip = [f"{watched}/media/", f"{watched}/a[1]", f"{watched}/spiele", "relativ/pfad", f"{watched}/kaputt\nname"]
    out = _run_raw(tmp_path, av.build_watch_command([str(watched)], minutes=5, mark=mark, skip_folders=skip))
    res = av.parse_scan_output(out, mark)
    assert sorted(path for path, _sig in res.findings) == sorted(
        str(watched / rel) for rel in ("keep.txt", "media2/y.bin", "a1/kept.bin")
    ), out

    everything = _run_raw(tmp_path, av.build_watch_command([str(watched)], minutes=5, mark=mark))
    assert av.parse_scan_output(everything, mark).files_scanned == 7  # ohne Ausnahmen wie bisher


def test_the_prune_expression_takes_only_absolute_paths_and_quotes_them():
    import shlex

    assert av._prune_expression([]) == ""
    assert av._prune_expression([
        "relativ", "", "/a\nb", "/a\rb", "/a\x00b", "/", "/*", "//./", "/a/../b", "/home/../etc", "/a/..",
    ]) == ""
    hostile = "/x'; rm -rf /tmp/y"
    # `/` nimmt nie alles aus; ein angehaengtes `/*` meint den Ordner selbst (wie beim Scan, `exclude_folder`).
    assert shlex.split(av._prune_expression(["/srv/media/", hostile, "/", "/srv/backup/**"])) == [
        "(", "-path", "/srv/media", "-o", "-path", "/srv/media/*",
        "-o", "-path", hostile, "-o", "-path", hostile + "/*",
        "-o", "-path", "/srv/backup", "-o", "-path", "/srv/backup/*", ")", "-prune", "-o",
    ]
    assert av._find_literal("/a[1]/*?\\") == "/a\\[1\\]/\\*\\?\\\\"
    # `find` nennt Pfade mit einfachen Schraegstrichen: doppelte und `/./` griffen sonst nie.
    assert shlex.split(av._prune_expression(["/srv//media/./filme/", "//daten"])) == [
        "(", "-path", "/srv/media/filme", "-o", "-path", "/srv/media/filme/*",
        "-o", "-path", "/daten", "-o", "-path", "/daten/*", ")", "-prune", "-o",
    ]


@pytest.mark.asyncio
async def test_the_defender_hands_the_excluded_folders_to_the_watcher():
    ctx = _FakeCtx(None, {"find -H": f"Scanned files: 0\n{MARK}0\n"})

    async def _settings():
        return {"exclude_paths": ["/srv/archiv"]}

    ctx.settings = SimpleNamespace(get=_settings)
    await _scan_once(ctx, kind="watch")
    watch = [c for c in ctx.commands if "find -H" in c]
    # Der Befehl steckt in Sperre und `as_root` (dort noch einmal gequotet): Ordner und `-prune` stehen darin.
    assert watch and all("-path /srv/archiv -o -path " in c and "-prune -o -type f" in c for c in watch), watch

    ctx = _FakeCtx(None, {"find -H": f"Scanned files: 0\n{MARK}0\n"})
    await _scan_once(ctx, kind="watch")
    assert not any("-prune" in c for c in ctx.commands if "find -H" in c)  # ohne Ausnahmen wie bisher


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine POSIX-Shell und find")
def test_the_watcher_also_checks_files_copied_with_an_old_modification_time(tmp_path):
    """Per Samba, Nextcloud-Sync, `cp -p` oder `rsync -a` kopierte Dateien behalten ihre alte Aenderungszeit (mtime). Der
    Waechter nimmt deshalb auch die Zeit des Eintrags (ctime) dazu, die das System beim Anlegen setzt."""
    import time

    watched = tmp_path / "freigabe"
    watched.mkdir()
    copied = watched / "rechnung.pdf.exe"
    copied.write_text("x")
    week_ago = time.time() - 7 * 24 * 3600
    os.utime(copied, (week_ago, week_ago))  # wie `cp -p`: mtime alt, ctime jetzt
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "clamscan").write_text(
        "#!/bin/sh\n"
        'for a in "$@"; do case "$a" in --file-list=*) list="${a#--file-list=}";; esac; done\n'
        'n=$(wc -l < "$list" | tr -d " "); sed "s/$/: Win.Test.EICAR_HC-1 FOUND/" "$list"\n'
        'echo "Scanned files: $n"; exit 1\n'
    )
    (bin_dir / "clamscan").chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}"}
    mark = av.new_rc_mark()
    cmd = av.build_watch_command([str(watched)], minutes=5, mark=mark)
    assert "\\( -mmin -5 -o -cmin -5 \\)" in cmd
    out = subprocess.run(["/bin/sh", "-c", cmd], capture_output=True, text=True, env=env, timeout=60, check=False)
    res = av.parse_scan_output(out.stdout, mark)
    assert [path for path, _sig in res.findings] == [str(copied)], out.stdout + out.stderr


def _scan_client():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from nodvard_deck_ext_shield.defender_api import build_routers

    started: list[list[str] | None] = []

    class _Def:
        async def target_hosts(self):
            return [Host(id="h1", name="pve2", display_name="pve2", address="10.0.0.2")]

        async def start_scans(self, hosts, kind, *, paths, trigger, auto_quarantine=True):
            started.append(paths)
            return ["s1"]

    async def settings():
        return {"auto_quarantine": True}

    ctx = SimpleNamespace(
        api=SimpleNamespace(current_actor=lambda: None, require_permission=lambda permission: lambda: None),
        settings=SimpleNamespace(get=settings),
    )
    _, manage = build_routers(ctx, _Def())
    app = FastAPI()
    app.include_router(manage)
    return TestClient(app), started


@pytest.mark.parametrize("paths", [["var/www"], ["/srv", "uploads"], ["  "]])
def test_a_custom_scan_without_full_paths_is_refused_instead_of_scanning_the_defaults(paths):
    client, started = _scan_client()
    res = client.post("/defender/scans", json={"kind": "custom", "paths": paths})
    assert res.status_code == 400 and started == []
    if paths != ["  "]:
        assert "vollem Pfad" in res.json()["detail"]


def test_a_custom_scan_gets_exactly_its_folders():
    client, started = _scan_client()
    assert client.post("/defender/scans", json={"kind": "custom", "paths": [" /srv/www ", "", "/tmp"]}).status_code == 200
    assert started == [["/srv/www", "/tmp"]]


@pytest.mark.asyncio
async def test_an_ignored_finding_can_be_watched_again():
    import asyncio
    from datetime import UTC, datetime

    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.models import Base, FindingRecord

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sm = async_sessionmaker(engine, expire_on_commit=False)
    ctx = _FakeCtx(sm, {"clamscan -r": CLAM_INFECTED})

    async def settings():
        return {"auto_quarantine": False}

    ctx.settings = SimpleNamespace(get=settings)
    defender = Defender(ctx)

    async def scan() -> None:
        await defender.start_scans(await defender.target_hosts(), "quick", paths=None, trigger="manual")
        for _ in range(100):
            await asyncio.sleep(0.02)
            if not defender.is_running("h1", "quick"):
                break

    await scan()
    found = {f["path"]: f["id"] for f in await defender.list_findings()}
    eicar = found["/tmp/eicar.com"]
    assert await defender.ignore(eicar)
    assert await defender.reopen(found["/home/user/x.sh"]) == (False, "Dieser Fund ist weder ignoriert noch wiederhergestellt.")
    assert (await defender.reopen(eicar))[0]
    notes = len(ctx.notes)
    await scan()
    statuses = sorted((f["path"], f["status"]) for f in await defender.list_findings())
    assert statuses == [("/home/user/x.sh", "detected"), ("/tmp/eicar.com", "detected")]
    assert len(ctx.notes) == notes + 1 and "/tmp/eicar.com" in ctx.notes[-1].body

    # Neben einem offenen Fund derselben Datei bleibt ein alter ignorierter Fund, wie er ist.
    async with sm() as session:
        (await session.get(FindingRecord, eicar)).status = "ignored"
        session.add(FindingRecord(id="f-old", scan_id="s0", host_id="h1", host_name="pve2", path="/home/user/x.sh",
                                  signature="Old.Sig", status="ignored", detected_at=datetime.now(UTC)))
        await session.commit()
    ok, message = await defender.reopen("f-old")
    assert not ok and "schon einen offenen Fund" in message
    await engine.dispose()


def test_reopen_route_answers_with_the_reason_and_logs_who_did_it():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from nodvard_deck_ext_shield.defender_api import build_routers

    audits: list[dict] = []
    answers = iter([(True, ""), (False, "Dieser Fund ist weder ignoriert noch wiederhergestellt.")])

    class _Def:
        async def reopen(self, finding_id):
            return next(answers)

    async def log(**kw):
        audits.append(kw)

    ctx = SimpleNamespace(api=SimpleNamespace(current_actor=lambda: None, require_permission=lambda permission: lambda: None), audit=SimpleNamespace(log=log))
    _, manage = build_routers(ctx, _Def())
    app = FastAPI()
    app.include_router(manage)
    client = TestClient(app)
    assert client.post("/defender/findings/f1/reopen").json() == {"ok": True}
    refused = client.post("/defender/findings/f1/reopen")
    assert refused.status_code == 409 and refused.json()["detail"].startswith("Dieser Fund ist weder")
    assert [(a["action"], a["reason"]) for a in audits] == [("shield.finding_reopened", "f1")]


@pytest.mark.asyncio
async def test_reopen_keeps_true_notes_and_refuses_beside_a_quarantined_file():
    from datetime import UTC, datetime

    from nodvard_deck_ext_shield.defender import QUARANTINE_FOLLOWING, QUARANTINE_LATE_UNKNOWN, UNRELIABLE_NOTE, Defender
    from nodvard_deck_ext_shield.models import Base, FindingRecord

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sm = async_sessionmaker(engine, expire_on_commit=False)
    defender = Defender(_FakeCtx(sm, {}))
    stale = f"Nach 5 Minuten kam keine Rückmeldung vom Server. {QUARANTINE_FOLLOWING.format(until='03:10')}"
    rows = [
        ("f-restored", "/srv/a.sh", "restored", stale),
        ("f-unsure", "/srv/b.sh", "ignored", UNRELIABLE_NOTE),
        ("f-old", "/srv/c.sh", "ignored", None),
        ("f-quarantined", "/srv/c.sh", "quarantined", None),
    ]
    async with sm() as session:
        for fid, path, state, note in rows:
            session.add(FindingRecord(id=fid, scan_id="s0", host_id="h1", host_name="pi", path=path, signature="Sig",
                                      status=state, note=note, detected_at=datetime.now(UTC)))
        await session.commit()

    assert await defender.reopen("f-restored") == (True, "")
    assert await defender.reopen("f-unsure") == (True, "")
    ok, message = await defender.reopen("f-old")
    assert not ok and "Quarantäne" in message
    found = {f["id"]: f for f in await defender.list_findings()}
    assert found["f-restored"]["status"] == "detected" and found["f-restored"]["note"] == QUARANTINE_LATE_UNKNOWN
    assert found["f-unsure"]["note"] == UNRELIABLE_NOTE
    assert found["f-old"]["status"] == "ignored"
    await engine.dispose()


@pytest.mark.asyncio
async def test_a_scan_survives_two_open_findings_for_one_file():
    import asyncio
    from datetime import UTC, datetime, timedelta

    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.models import Base, FindingRecord, ScanRecord

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sm = async_sessionmaker(engine, expire_on_commit=False)
    ctx = _FakeCtx(sm, {"clamscan -r": CLAM_INFECTED})

    async def settings():
        return {"auto_quarantine": False}

    ctx.settings = SimpleNamespace(get=settings)
    now = datetime.now(UTC)
    async with sm() as session:
        for fid, age in (("f-a", 2), ("f-b", 1)):
            session.add(FindingRecord(id=fid, scan_id="s0", host_id="h1", host_name="pi", path="/tmp/eicar.com",
                                      signature="Win.Test.EICAR_HC-1", status="detected",
                                      detected_at=now - timedelta(hours=age)))
        await session.commit()
    defender = Defender(ctx)
    (scan_id,) = await defender.start_scans(await defender.target_hosts(), "quick", paths=None, trigger="manual")
    for _ in range(100):
        await asyncio.sleep(0.02)
        if not defender.is_running("h1", "quick"):
            break
    async with sm() as session:
        assert (await session.get(ScanRecord, scan_id)).status == "infected"
        assert (await session.get(FindingRecord, "f-b")).scan_id == scan_id
    await engine.dispose()


def test_install_package_names_match_the_root_helper():
    script = av.HELPER_FILE.read_text(encoding="ascii")
    for names in av.INSTALL_PACKAGES.values():
        assert f"pkg_install {' '.join(shlex.quote(name) for name in names)}" in script


@pytest.mark.parametrize(("package", "output", "reason"), [
    ("lynis", "@@manager\napk\n@@available\nno\n@@end\n", av.LYNIS_NOT_FOR_ALPINE),
    ("clamav", "@@manager\napk\n@@available\nno\n@@end\n", av.PACKAGE_UNAVAILABLE),
    ("lynis", "@@manager\napt\n@@available\nno\n@@end\n", av.PACKAGE_UNAVAILABLE_APT),
    ("lynis", "\x1b[0m@@manager\napt\n@@available\nno\n@@end\n", av.PACKAGE_UNAVAILABLE_APT),
    ("lynis", "@@manager\napt\n@@available\nunknown\n@@end\n", None),
    ("lynis", "@@manager\napk\n@@available\nunknown\n@@end\n", None),
    ("lynis", "@@manager\napk\n@@available\nyes\n@@end\n", None),
    ("lynis", "@@manager\ndnf\n@@available\nunknown\n@@end\n", None),
    ("lynis", "@@manager\napk\n@@available\nno\n", None),
    ("lynis", "@@available\nno\n@@end\n", None),
    ("lynis", "", None),
])
def test_install_failure_reason_reads_the_package_source_facts(package, output, reason):
    assert av.install_failure_reason(package, output) == reason


def test_install_facts_commands_only_read():
    for command in av.INSTALL_FACTS_COMMANDS.values():
        assert match_deny_patterns(command) is None
        assert not re.search(r"apt-get (?:update|install)|apk (?:add|update)|dnf install|sudo", command)


def test_only_the_apt_message_mentions_universe():
    assert "universe" in av.PACKAGE_UNAVAILABLE_APT
    assert "universe" not in av.PACKAGE_UNAVAILABLE and "Ubuntu" not in av.PACKAGE_UNAVAILABLE
