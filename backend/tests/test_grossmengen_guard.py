from __future__ import annotations

import ast
import re
import sys
from pathlib import Path, PureWindowsPath

import pytest


ROOT = Path(__file__).parents[2]
INVENTORY = Path(__file__).with_name("GROSSMENGEN.md")


def test_route_identifiers_use_posix_paths(monkeypatch):
    relative_to = type(ROOT).relative_to

    def windows_relative_to(path, *other):
        return PureWindowsPath(relative_to(path, *other))

    monkeypatch.setattr(type(ROOT), "relative_to", windows_relative_to)
    found = _list_routes()
    assert "backend/src/nodvard_deck/api/v1/notifications.py::list_notifications" in found
    assert all("\\" not in route for route in found)


@pytest.mark.parametrize("annotation", ["dict", "dict[str, Any]"])
def test_object_list_routes_are_included(tmp_path, monkeypatch, annotation):
    monkeypatch.setattr(sys.modules[__name__], "ROOT", tmp_path)
    api = tmp_path / "backend/src/nodvard_deck/api"
    api.mkdir(parents=True)
    (api / "history.py").write_text(
        f'@router.get("/history")\nasync def history() -> {annotation}:\n'
        '    return await collect_history()\n', encoding="utf-8",
    )
    assert _list_routes() == {"backend/src/nodvard_deck/api/history.py::history"}


def test_proxmox_tasks_are_included():
    found = {route.replace("\\", "/") for route in _list_routes()}
    assert "extensions/proxmox/src/nodvard_deck_ext_proxmox/__init__.py::task_history" in found


def test_docker_event_limit_is_documented():
    path = ROOT / "extensions/docker/src/nodvard_deck_ext_docker/events.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    limit = next(
        ast.literal_eval(node.value) for node in tree.body
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "MAX_EVENTS" for target in node.targets
        )
    )
    row = next(
        line for line in INVENTORY.read_text(encoding="utf-8").splitlines()
        if f"`{path.relative_to(ROOT).as_posix()}::list_events`" in line
    )
    columns = [column.strip() for column in row.strip("|").split("|")]
    assert columns[2] == "`timeNano` (sonst `time`) absteigend"
    assert columns[3] == f"höchstens {limit} (`MAX_EVENTS`), kein Nachladen"
    assert columns[4] == "Typ- und Aktionsfilter vor Kürzung; `oldest` aus allen gültigen Rohereignissen"


@pytest.mark.parametrize("decorator", ['router.get("/widgets/history")', 'router.post("/history")'])
def test_object_widgets_and_writes_are_not_list_candidates(tmp_path, monkeypatch, decorator):
    monkeypatch.setattr(sys.modules[__name__], "ROOT", tmp_path)
    api = tmp_path / "backend/src/nodvard_deck/api"
    api.mkdir(parents=True)
    (api / "history.py").write_text(
        f'@{decorator}\nasync def history() -> dict:\n    return {{"data": []}}\n', encoding="utf-8",
    )
    assert _list_routes() == set()


def _list_routes() -> set[str]:
    routes: set[str] = set()
    roots = (ROOT / "backend/src/nodvard_deck/api", ROOT / "extensions")
    for root in roots:
        for path in root.rglob("*.py"):
            if {"tests", "migrations", "frontend"} & set(path.parts):
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                is_get = any(
                    isinstance(decorator, ast.Call)
                    and isinstance(decorator.func, ast.Attribute)
                    and decorator.func.attr == "get"
                    for decorator in node.decorator_list
                )
                annotation = ast.unparse(node.returns).lower() if node.returns else ""
                known_list_name = node.name.startswith(("list_", "old_tokens", "events", "scans", "findings", "audits"))
                object_response = "dict" in annotation and not any(
                    isinstance(decorator, ast.Call)
                    and decorator.args
                    and isinstance(decorator.args[0], ast.Constant)
                    and isinstance(decorator.args[0].value, str)
                    and decorator.args[0].value.startswith("/widgets/")
                    for decorator in node.decorator_list
                )
                if is_get and ("list" in annotation or known_list_name or object_response):
                    routes.add(f"{path.relative_to(ROOT).as_posix()}::{node.name}")
    return routes


def test_every_list_route_is_in_large_volume_inventory():
    documented = set(re.findall(r"`((?:backend/src|extensions)/[^`]+\.py::\w+)`", INVENTORY.read_text(encoding="utf-8")))
    found = _list_routes()
    assert found == documented, (
        "Die Bestandsliste der Listen-APIs ist nicht aktuell. Ergänze oder entferne die Route in "
        "backend/tests/GROSSMENGEN.md und dokumentiere Quelle, Sortierung, Grenze, Filterreihenfolge und Zähler. "
        f"Neu: {sorted(found - documented)}; nicht mehr vorhanden: {sorted(documented - found)}"
    )
