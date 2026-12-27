#!/usr/bin/env python3
"""Aktuelle Shield-Quellen vollständig einlesen und Grenzen prüfen."""

from __future__ import annotations

import argparse
import asyncio
import json
import subprocess
import sys
import tempfile
import time
from contextlib import nullcontext
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
SOURCE_TIMEOUT_SECONDS = 20 * 60
# Bleibt unter den Zeitgrenzen der Workflows, damit statt eines Abbruchs ein Bericht herauskommt.
UBUNTU_TIMEOUT_SECONDS = 45 * 60
MEMORY_LIMITS = {"ubuntu": 384 * 1024 * 1024}
for directory in ("sdk/python", "backend/src", "extensions/shield/src"):
    sys.path.insert(0, str(ROOT / directory))

# Erst nach dem sys.path-Eingriff oben importierbar, daher E402 hier gewollt.
from nodvard_deck_ext_shield import cve  # noqa: E402


def summarize(name: str, audit: cve.SourceAudit, seconds: float, memory: int, error: str | None = None) -> dict:
    result = {"source": name, **asdict(audit), "seconds": seconds, "peak_memory_bytes": memory, "error": error}
    result["skipped"] = dict(audit.skipped)
    for measurement in result["limits"].values():
        measurement["percent"] = 100 * measurement["value"] / measurement["limit"]
    result["ok"] = bool(
        audit.complete and audit.entries and not error
        and all(value["percent"] <= 80 for value in result["limits"].values())
    )
    return result


def exit_code(results: list[dict]) -> int:
    return int(not results or any(not result["ok"] for result in results))


def format_result(result: dict) -> str:
    skipped = ", ".join(f"{reason}: {count}" for reason, count in sorted(result["skipped"].items())) or "keine"
    limits = ", ".join(
        f"{name} {value['value']}/{value['limit']} ({value['percent']:.2f} %)"
        + (f" [{value['entry']}]" if value["entry"] else "")
        for name, value in sorted(result["limits"].items())
    ) or "keine"
    error = " ".join((result["error"] or "").splitlines())
    return (
        f"{result['source']}: {'OK' if result['ok'] else 'FEHLER'}; Download {result['download_bytes']} Byte; "
        f"Dauer {result['seconds']:.2f} s; gelesen {result['entries']}; übersprungen {skipped}; "
        f"größter Eintrag {result['largest_values']} Werte, {result['largest_chars']} Zeichen; "
        f"Grenzen {limits}; Speicherspitze {result['peak_memory_bytes']} Byte; "
        f"vollständig {'ja' if result['complete'] else 'nein'}"
        + (f"; {error}" if error else "")
    )


def memory_peak() -> int:
    if sys.platform != "win32":
        import resource

        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return int(peak if sys.platform == "darwin" else peak * 1024)

    import ctypes
    from ctypes import wintypes

    class Counters(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD)] + [
            (name, ctypes.c_size_t) for name in (
                "PeakWorkingSetSize", "WorkingSetSize", "QuotaPeakPagedPoolUsage", "QuotaPagedPoolUsage",
                "QuotaPeakNonPagedPoolUsage", "QuotaNonPagedPoolUsage", "PagefileUsage", "PeakPagefileUsage",
            )
        ]

    counters = Counters()
    counters.cb = ctypes.sizeof(counters)
    current = ctypes.windll.kernel32.GetCurrentProcess
    current.restype = wintypes.HANDLE
    get_memory = ctypes.windll.psapi.GetProcessMemoryInfo
    get_memory.argtypes = [wintypes.HANDLE, ctypes.POINTER(Counters), wintypes.DWORD]
    if not get_memory(current(), ctypes.byref(counters), counters.cb):
        raise OSError("Die Speicherspitze konnte nicht gelesen werden.")
    return counters.PeakWorkingSetSize


async def check_source(name: str, cache_dir: str | None = None) -> dict:
    import httpx

    audit = cve.SourceAudit()
    started = time.monotonic()
    error = None
    cache = nullcontext(cache_dir) if cache_dir is not None else tempfile.TemporaryDirectory(prefix="shield-cve-")
    with cache as directory:
        try:
            async with httpx.AsyncClient() as http:
                ctx = SimpleNamespace(data_dir=directory, http=http)
                await cve.audit_source(ctx, name, audit)
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
    try:
        memory = memory_peak()
    except OSError as exc:
        memory = 0
        error = error or str(exc)
    if name in MEMORY_LIMITS:
        audit.measure("Speicherspitze", memory, MEMORY_LIMITS[name])
    return summarize(name, audit, time.monotonic() - started, memory, error)


def run_source(name: str) -> dict:
    started = time.monotonic()
    timeout = SOURCE_TIMEOUT_SECONDS
    if name == "ubuntu":
        timeout = UBUNTU_TIMEOUT_SECONDS
    try:
        with tempfile.TemporaryDirectory(prefix="shield-cve-") as directory:
            process = subprocess.run(
                [sys.executable, str(Path(__file__).resolve()), "--cache-dir", directory, "--quelle", name, "--worker"],
                check=False, capture_output=True, text=True, encoding="utf-8", timeout=timeout,
            )
    except subprocess.TimeoutExpired:
        return summarize(name, cve.SourceAudit(), time.monotonic() - started, 0,
                         f"Die Quellenprüfung hat das Zeitlimit von {timeout:g} Sekunden überschritten.")
    except OSError as exc:
        return summarize(name, cve.SourceAudit(), time.monotonic() - started, 0, str(exc))
    try:
        result = json.loads(process.stdout)
        if result["source"] != name or process.returncode != exit_code([result]):
            raise ValueError
        return result
    except (ValueError, KeyError, TypeError):
        return summarize(name, cve.SourceAudit(), time.monotonic() - started, 0,
                         process.stderr.strip() or "Der Prüfprozess wurde abgebrochen.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="Zusammenfassung als JSON ausgeben")
    parser.add_argument("--quelle", action="append", choices=sorted(cve.SOURCE_READERS), help="Nur diese Quelle prüfen")
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--cache-dir", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    names = list(dict.fromkeys(args.quelle or cve.SOURCE_READERS))
    if args.worker:
        if len(names) != 1:
            parser.error("Der Prüfprozess benötigt genau eine Quelle.")
        result = asyncio.run(check_source(names[0], args.cache_dir))
        print(json.dumps(result, ensure_ascii=False))
        return exit_code([result])
    results = []
    for name in names:
        result = run_source(name)
        results.append(result)
        if not args.json:
            print(format_result(result), flush=True)
    code = exit_code(results)
    if args.json:
        print(json.dumps({"ok": code == 0, "sources": results}, ensure_ascii=False))
    return code


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    raise SystemExit(main())
