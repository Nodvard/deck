"""Liest Bot-Metadaten zur bestätigten Übernahme in Deck."""
from __future__ import annotations

import json
import re
from typing import Any

from . import commands
from .executor import DEFAULT_BASE_NAME, desired_spec, secret_names


async def find_bots(ctx: Any, store: Any, host: Any, *, missing_base_ok: bool = False) -> list[dict[str, Any]]:
    base = await store.base_dir(host.id)
    if base is None:
        home = await ctx.exec.run_argv(host, commands.resolve_home(), timeout_s=15)
        if home.exit_code:
            raise ValueError("Der Heimordner ließ sich nicht lesen.")
        base = f"{home.stdout.strip()}/{DEFAULT_BASE_NAME}"
    if problem := commands.base_problem(base):
        raise ValueError(problem)
    argv = commands.base_stat(base)
    if missing_base_ok:
        # stat meldet fehlende Pfade und verweigerten Zugriff mit demselben Exitcode.
        argv = ["env", "LC_ALL=C", *argv]
    info = await ctx.exec.run_argv(host, argv, timeout_s=15)
    if missing_base_ok and info.exit_code == 1:
        missing = re.compile(
            rf"""stat: (?:cannot statx?|can't stat) (['"]?){re.escape(base)}\1: No such file or directory"""
        )
        diagnostics = [line.strip() for line in info.stderr.splitlines() if line.lstrip().startswith("stat:")]
        if len(diagnostics) == 1 and missing.fullmatch(diagnostics[0]):
            return []
    if info.exit_code or info.stdout.strip().split(maxsplit=2)[-1:] != ["directory"]:
        raise ValueError("Der Bot-Basisordner fehlt oder ist eine Verknüpfung.")
    folders = await ctx.exec.run_argv(host, commands.list_folders(base), timeout_s=30)
    if folders.exit_code:
        raise ValueError("Die Bot-Ordner ließen sich nicht lesen.")
    known = await store.bots()
    found = []
    for name in folders.stdout.splitlines():
        if not commands.NAME_RE.fullmatch(name) or name in known:
            continue
        path = f"{base}/{name}/bot.json"
        item = {"name": name, "base_dir": base, "complete": False}
        mode = await ctx.exec.run_argv(host, commands.base_stat(path), timeout_s=15)
        if mode.exit_code == 0 and mode.stdout.strip().split(maxsplit=2)[-1] in {"regular file", "regular empty file"}:
            raw = await ctx.exec.run_argv(host, commands.read_metadata(path), timeout_s=15)
            try:
                if raw.exit_code or len(raw.stdout) > 65536:
                    raise ValueError("Metadaten zu groß.")
                entry = json.loads(raw.stdout)
                if entry["name"] != name:
                    raise ValueError("Name passt nicht zum Ordner.")
                spec = desired_spec(entry, base)
                names = secret_names(entry)
                item.update(complete=True, entry={
                    "host_id": host.id, "name": name, "template": entry["template"], "state": "ready",
                    "desired": {"memory_mb": spec.memory_mb, "cpus": spec.cpus, "autostart": spec.autostart},
                    "applied_hash": "", "secrets_version": 0, "applied_secrets_version": 0, "secrets_missing": bool(names),
                    "secret_names": names,
                })
            except (KeyError, TypeError, ValueError):
                pass
        found.append(item)
    return found
