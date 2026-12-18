"""Schnellscan auf großen und kleinen Servern."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

EXT = Path(__file__).resolve().parents[2] / "extensions" / "shield"
MARK = "@@scan-rc-0123456789abcdef="
FALLBACK = "@@scan-clamd-fallback-0123456789abcdef"


@pytest.fixture(autouse=True)
def shield_path(monkeypatch):
    monkeypatch.syspath_prepend(str(EXT / "src"))
    yield
    for name in list(sys.modules):
        if name.startswith("nodvard_deck_ext_shield"):
            del sys.modules[name]


def test_quick_scan_timeout_matches_the_setting():
    from nodvard_deck_ext_shield.defender import scan_timeout

    spec = json.loads((EXT / "settings.schema.json").read_text(encoding="utf-8"))["properties"]["quick_scan_timeout_min"]
    assert scan_timeout("quick", {}) == spec["default"] * 60 == 3600
    for value, expected in [(0, 60), (-1, 20), (120, 120), (5000, 240)]:
        assert scan_timeout("quick", {"quick_scan_timeout_min": value}) == expected * 60
    assert scan_timeout("deep", {"quick_scan_timeout_min": 120}) == 14400
    assert scan_timeout("deep", {"deep_scan_timeout_hours": 8}) == 8 * 3600


def test_quick_scan_requires_a_supported_helper():
    from nodvard_deck_ext_shield import antivirus as av

    assert av.HELPER_QUICK_SCAN_VERSION >= 42
    assert av.HELPER_BUNDLED[0] >= av.HELPER_QUICK_SCAN_VERSION


@pytest.mark.parametrize("found", [False, True])
def test_time_limit_never_means_clean_and_names_the_settings(found):
    from nodvard_deck_ext_shield import antivirus as av

    output = ("/home/x: Test.Signature FOUND\n" if found else "Scanned files: 4000\n")
    output += "@@scan-timeout-0123456789abcdef\n"
    result = av.parse_scan_output(output, MARK, ["/home"], 7200)
    assert result.status == ("infected" if found else "error")
    text = result.hint if found else result.error
    assert "Ausgenommene Ordner" in text
    assert "Ordner für den Schnellscan" in text
    assert "Zeitlimit für den Schnellscan" in text
    assert "ungeprüft" in text


def test_quick_scan_reports_when_all_paths_are_missing():
    from nodvard_deck_ext_shield import antivirus as av

    missing = "@@scan-root-unavailable-0123456789abcdef\n"
    result = av.parse_scan_output(missing * 2, MARK, ["/home", "/srv"])

    assert result.status == "error" and result.section_incomplete and not result.aborted
    assert result.error == av.SCAN_ROOT_UNAVAILABLE_MESSAGE


@pytest.mark.parametrize("found", [False, True])
@pytest.mark.parametrize("fallback", [False, True])
def test_quick_scan_reports_an_unreadable_directory(found, fallback):
    from nodvard_deck_ext_shield import antivirus as av

    hit = "/home/evil: Test.Signature FOUND\n" if found else ""
    retry = "@@scan-retry-0123456789abcdef\n" if fallback else ""
    mode = "fallback" if fallback else "standalone"
    output = (
        f"{retry}{hit}Scanned files: 1\nInfected files: {int(found)}\nTotal errors: 1\n"
        f"@@scan-{mode}-0123456789abcdef\n{MARK}2\n"
    )
    result = av.parse_scan_output(output, MARK, ["/home"])
    assert result.status == ("infected" if found else "error")
    assert result.section_incomplete and result.unreliable and result.files_scanned == 1
    assert "konnte es 1 Datei(en) oder Ordner nicht lesen" in result.error
    assert result.findings == ([("/home/evil", "Test.Signature")] if found else [])


@pytest.mark.parametrize("found", [False, True])
def test_quick_scan_keeps_the_missing_path_notice_after_timeout(found):
    from nodvard_deck_ext_shield import antivirus as av

    hit = "/home/x: Test.Signature FOUND\n" if found else ""
    output = f"@@scan-root-unavailable-0123456789abcdef\n{hit}@@scan-timeout-0123456789abcdef\n"
    result = av.parse_scan_output(output, MARK, ["/home", "/srv"], 7200)

    assert result.status == ("infected" if found else "error")
    assert (result.aborted and result.paths_unsure) if found else result.timed_out
    text = result.hint if found else result.error
    assert av.SCAN_ROOT_UNAVAILABLE_MESSAGE in text
    assert "Zeitüberschreitung" in text


def test_memory_refusal_is_an_error():
    from nodvard_deck_ext_shield import antivirus as av

    result = av.parse_scan_output("@@scan-memory-0123456789abcdef\n", MARK, ["/home"])
    assert result.status == "error" and result.files_scanned is None
    assert "Arbeitsspeicher" in result.error and "Schnellscan" in result.error
    assert "deaktivieren" in result.error


def test_standalone_summary_counts_a_confirmed_daemon_hit_once():
    from nodvard_deck_ext_shield import antivirus as av

    hit = "/home/evil: Test.Signature FOUND\n"
    output = f"{hit}ERROR: connection lost\n{FALLBACK}\n{hit}Scanned files: 2\nInfected files: 1\n{MARK}1\n"
    result = av.parse_scan_output(output, MARK, ["/home"])
    assert result.findings == [("/home/evil", "Test.Signature")]
    assert result.infected == 1 and result.files_scanned == 2 and not result.unreliable


async def test_quick_scan_uses_the_configured_limit_for_server_and_connection():
    from contextlib import nullcontext

    from nodvard_deck_ext_shield.defender import Defender

    run = AsyncMock(side_effect=TimeoutError)
    ctx = SimpleNamespace(exec=SimpleNamespace(run=run, read_access=lambda host: nullcontext()))
    result, _, _ = await Defender(ctx)._scan_on_host(
        SimpleNamespace(id="h1"), "s1", "quick", ["/home"], {"quick_scan_timeout_min": 120},
    )
    command = run.call_args.args[1]
    assert run.call_args.kwargs["timeout_s"] == 7200
    assert "7155" in command and "clamdscan" in command
    assert result.status == "error" and "Ausgenommene Ordner" in result.error


@pytest.mark.parametrize("failure", ["error", "timeout", "connection"])
@pytest.mark.parametrize("found", [False, True])
async def test_sections_keep_findings_and_never_clear_a_partial_scan(failure, found):
    from nodvard_deck_ext_shield import antivirus as av
    from nodvard_deck_ext_shield.defender import Defender

    defender = Defender(SimpleNamespace())
    failed = av.ScanResult(status="error", error="Verbindung abgebrochen.")
    if failure == "timeout":
        failed = av.parse_scan_output("@@scan-timeout-0123456789abcdef\n", MARK, ["/root"], 3600)
    elif failure == "connection":
        failed = av.parse_scan_output("Scanned files: 8\n", MARK, ["/root"], 3600)
    findings = [("/home/x", "Test")] if found else []
    defender._scan_on_host = AsyncMock(side_effect=[
        (av.ScanResult(status="infected" if found else "clean", infected=int(found), files_scanned=12,
                       findings=findings), "first", 0),
        (failed, "stopped", 0),
    ])
    defender._quick_progress = AsyncMock()
    result, output, _ = await defender._quick_scan(
        SimpleNamespace(id="h1"), "s1", ["/home", "/root", "/srv"], {},
    )
    assert result.status == ("infected" if found else "error") and result.findings == findings
    assert result.aborted and result.unreliable and result.paths_unsure
    assert "ungeprüft" in result.hint and "Ausgenommene Ordner" in result.hint
    assert "first" in output and "stopped" in output
    assert defender._scan_on_host.await_count == 2
    assert [call.args[1] for call in defender._quick_progress.call_args_list] == [
        "Ordner 1 von 3: /home", "Ordner 2 von 3: /root",
    ]


async def test_sections_only_report_clean_after_all_folders():
    from nodvard_deck_ext_shield import antivirus as av
    from nodvard_deck_ext_shield.defender import Defender

    defender = Defender(SimpleNamespace())
    defender._quick_progress = AsyncMock()
    defender._scan_on_host = AsyncMock(side_effect=[
        (av.ScanResult(status="clean", files_scanned=12), "one", 0),
        (av.ScanResult(status="clean", files_scanned=8), "two", 0),
    ])
    result, _, _ = await defender._quick_scan(SimpleNamespace(id="h1"), "s1", ["/home", "/root"], {})
    assert result.status == "clean" and result.files_scanned == 20
    assert defender._scan_on_host.await_count == 2


@pytest.mark.parametrize("found", [False, True])
async def test_sections_continue_after_a_daemon_scan_with_unconfirmed_coverage(found):
    from nodvard_deck_ext_shield import antivirus as av
    from nodvard_deck_ext_shield.defender import Defender

    defender = Defender(SimpleNamespace())
    defender._quick_progress = AsyncMock()
    daemon_hit = "/home/a: Test.Signature FOUND\n" if found else ""
    standalone_hit = "/srv/b: Test.Signature FOUND\n" if found else ""
    partial = av.parse_scan_output(f"{daemon_hit}@@scan-clamd-incomplete-0123456789abcdef\n", MARK, ["/home"])
    complete = av.parse_scan_output(f"{standalone_hit}Scanned files: 8\n{MARK}{int(found)}\n", MARK, ["/srv"])
    defender._scan_on_host = AsyncMock(side_effect=[(partial, "daemon", 0), (complete, "standalone", 0)])
    result, output, _ = await defender._quick_scan(SimpleNamespace(id="h1"), "s1", ["/home", "/srv"], {})
    assert defender._scan_on_host.await_count == 2 and "standalone" in output
    assert result.status == ("infected" if found else "error")
    assert "Ordner 1 von 2" in result.error and "unvollständig" in result.error
    assert result.confirmed_paths == ({"/srv/b"} if found else set())
    assert result.findings == ([("/home/a", "Test.Signature"), ("/srv/b", "Test.Signature")] if found else [])


async def test_sections_without_folders_are_not_clean():
    from nodvard_deck_ext_shield.defender import Defender

    result, _, _ = await Defender(SimpleNamespace())._quick_scan(SimpleNamespace(id="h1"), "s1", [], {})
    assert result.status == "error" and "Keine Ordner" in result.error


async def test_sections_keep_each_missing_folder_after_incomplete_daemon_coverage():
    from nodvard_deck_ext_shield import antivirus as av
    from nodvard_deck_ext_shield.defender import Defender

    defender = Defender(SimpleNamespace())
    defender._quick_progress = AsyncMock()
    partial = av.parse_scan_output("@@scan-clamd-incomplete-0123456789abcdef\n", MARK, ["/home"])
    missing = av.parse_scan_output("@@scan-root-unavailable-0123456789abcdef\n", MARK, ["/srv"])
    defender._scan_on_host = AsyncMock(side_effect=[
        (partial, "daemon", 0), (missing, "missing", 0),
        (av.ScanResult(status="clean", files_scanned=3), "done", 0),
    ])

    result, _, _ = await defender._quick_scan(SimpleNamespace(id="h1"), "s1", ["/home", "/srv", "/root"], {})

    assert result.status == "error" and defender._scan_on_host.await_count == 3
    for message in (result.error, result.hint):
        assert "Ordner 1 von 3: /home" in message and "unvollständig" in message
        assert "Ordner 2 von 3: /srv" in message and "nicht erreichbar" in message


@pytest.mark.parametrize("ending", ["clamd-incomplete", "timeout"])
async def test_sections_keep_ambiguous_findings_and_the_reason(ending):
    from nodvard_deck_ext_shield import antivirus as av
    from nodvard_deck_ext_shield.defender import (
        Defender,
        _unreliable_hint,
        _unsure_note,
    )

    output = f"/home/anfang\n/home/rest: Test.Signature FOUND\n@@scan-{ending}-0123456789abcdef\n"
    partial = av.parse_scan_output(output, MARK, ["/home"], 3600)
    assert partial.ambiguous_output and partial.paths_unsure
    assert partial.section_incomplete is (ending == "clamd-incomplete")
    assert "nicht eindeutig lesbar" in partial.hint
    defender = Defender(SimpleNamespace())
    defender._quick_progress = AsyncMock()
    defender._scan_on_host = AsyncMock(side_effect=[
        (partial, output, 0), (av.ScanResult(status="clean", files_scanned=8), "done", 0),
    ])

    result, _, _ = await defender._quick_scan(SimpleNamespace(id="h1"), "s1", ["/home", "/srv"], {})

    assert result.status == "infected" and result.unreliable and result.ambiguous_output
    assert result.findings == [("/home/rest", "Test.Signature")] and not result.confirmed_paths
    assert "nicht eindeutig lesbar" in _unreliable_hint(result)
    assert "nicht eindeutig lesbar" in _unsure_note(result)
    assert defender._scan_on_host.await_count == (2 if ending == "clamd-incomplete" else 1)
    assert ("unvollständig" if ending == "clamd-incomplete" else "abgebrochen") in result.hint


async def test_section_progress_is_saved_and_broadcast():
    from contextlib import asynccontextmanager

    from nodvard_deck_ext_shield.defender import Defender, scan_out

    row = SimpleNamespace(status="running", output_tail=None, files_scanned=None)
    session = SimpleNamespace(get=AsyncMock(return_value=row))

    @asynccontextmanager
    async def db_session():
        yield session

    ws = AsyncMock()
    defender = Defender(SimpleNamespace(db=SimpleNamespace(session=db_session), ws=SimpleNamespace(broadcast=ws)))
    await defender._quick_progress("s1", "Ordner 2 von 5: /home", 12)
    assert row.output_tail == "Ordner 2 von 5: /home" and row.files_scanned == 12
    ws.assert_awaited_once_with("defender", {"scan": "s1"})
    row.__dict__.update(id="s1", host_id="h1", host_name="server", kind="quick", paths=["/home"], trigger="manual",
                        infected=0, error=None, started_at=None, finished_at=None)
    assert scan_out(row, show_output=True)["progress"] == row.output_tail
    row.status = "error"
    assert scan_out(row, show_output=True)["progress"] is None


@pytest.mark.parametrize("show_output", [False, True])
@pytest.mark.parametrize("kind,status,progress", [
    ("quick", "running", "Ordner 2 von 5: /home"), ("quick", "error", None), ("deep", "running", None),
])
def test_scan_progress_respects_output_access(show_output, kind, status, progress):
    from nodvard_deck_ext_shield.defender import scan_out

    row = SimpleNamespace(
        id="s1", host_id="h1", host_name="server", kind=kind, paths=["/home"], trigger="manual", status=status,
        files_scanned=12, infected=0, error="Fehler bei /home", output_tail="Ordner 2 von 5: /home",
        started_at=None, finished_at=None,
    )
    result = scan_out(row, show_output=show_output)
    assert result["progress"] == (progress if show_output else None)
    assert result["error"] == (row.error if show_output else None)
    assert result["output_tail"] == (row.output_tail if show_output else None)
    assert result["output_hidden"] is not show_output


async def test_sections_are_used_when_enabled():
    from nodvard_deck_ext_shield import antivirus as av
    from nodvard_deck_ext_shield.defender import Defender

    defender = Defender(SimpleNamespace())
    defender._settings = AsyncMock(return_value={"quick_scan_sections": True})
    defender._pentest_tool_scope = AsyncMock(return_value=(["/usr/share/exploitdb"], "server-identity"))
    defender._quick_scan = AsyncMock(return_value=(av.ScanResult(status="clean"), "done", 0))
    defender._scan_on_host = AsyncMock()
    defender._record_scan = AsyncMock()
    await defender._run_scan(SimpleNamespace(id="h1"), "s1", "quick", ["/home", "/root"])
    defender._quick_scan.assert_awaited_once()
    args = defender._quick_scan.call_args
    assert args.args[3]["exclude_paths"] == ["/usr/share/exploitdb"]
    assert args.kwargs == {"expected_ssh_identity": "server-identity"}
    defender._scan_on_host.assert_not_awaited()
