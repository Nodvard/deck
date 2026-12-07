"""`.github/workflows/ci.yml`: Rechte des Laufs.

Die CI checkt nur aus, baut und testet. Das `GITHUB_TOKEN`, das GitHub jedem Lauf gibt, darf darum nur lesen: fuer den
ganzen Workflow festgelegt, damit auch ein spaeter dazukommender Job nicht still mit den Standardrechten des
Repositorys laeuft (die koennen Schreibrechte sein). Die Tests lesen nur die YAML-Struktur.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

CI = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "ci.yml"


def _workflow() -> dict:
    yaml = pytest.importorskip("yaml")
    return yaml.safe_load(CI.read_text(encoding="utf-8"))


def test_the_token_may_only_read_for_the_whole_workflow():
    assert _workflow()["permissions"] == {"contents": "read"}


def test_no_job_asks_for_more():
    for name, job in _workflow()["jobs"].items():
        permissions = job.get("permissions", {})
        assert permissions in ({}, {"contents": "read"}), (name, permissions)


def test_no_secrets_in_the_ci():
    assert re.findall(r"\bsecrets\b", CI.read_text(encoding="utf-8")) == []


def _root_step_files() -> set[str]:
    text = CI.read_text(encoding="utf-8")
    steps = re.findall(r"^\s*- run: (sudo .*-m needs_root\b.*)$", text, re.MULTILINE)
    files = set()
    for step in steps:
        for name in re.findall(r"(?:backend|deploy/updater)/tests(?:/test_\w+\.py)?\b", step):
            path = CI.parents[2] / name
            files.update(p.relative_to(CI.parents[2]).as_posix()
                         for p in (path.glob("test_*.py") if path.is_dir() else [path]))
    return files


def _has_root_marker(node) -> bool:
    return any(isinstance(n, ast.Attribute) and n.attr == "needs_root"
               and ast.unparse(n.value) == "pytest.mark" for n in ast.walk(node))


def test_every_file_with_the_needs_root_marker_runs_in_the_root_step_of_the_ci():
    in_ci = _root_step_files()
    assert in_ci, "kein Schritt mit sudo und -m needs_root in der CI"
    used = {p.relative_to(CI.parents[2]).as_posix()
            for folder in ("backend/tests", "deploy/updater/tests")
            for p in (CI.parents[2] / folder).glob("test_*.py")
            if p.name != Path(__file__).name and _has_root_marker(ast.parse(p.read_text(encoding="utf-8")))}
    assert used <= in_ci, f"Dateien mit dem Marker needs_root, die die CI nie als root ausführt: {sorted(used - in_ci)}"


_ROOT_ONLY = re.compile(r"getuid\(\)\)?\s*!=\s*0|geteuid\(\)\s*!=\s*0")


def _root_bindings(tree, roots=(), markers=()) -> tuple[set[str], set[str]]:
    roots, markers = set(roots), set(markers)
    bindings = {}
    for node in tree.body:
        if isinstance(node, ast.Assign):
            bindings.update((target.id, node.value) for target in node.targets if isinstance(target, ast.Name))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and not node.name.startswith("test_"):
            bindings[node.name] = node
    while True:
        before = (roots.copy(), markers.copy())
        for name, node in bindings.items():
            names = {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}
            if _ROOT_ONLY.search(ast.unparse(node)) or names & roots:
                roots.add(name)
            if _has_root_marker(node) or names & markers:
                markers.add(name)
        if before == (roots, markers):
            return roots, markers


def _root_only_tests_without_marker_or_ci_step() -> list[str]:
    in_ci = _root_step_files()
    problems = []
    tests = [path for folder in ("backend/tests", "deploy/updater/tests")
             for path in (CI.parents[2] / folder).glob("test_*.py")]
    support = CI.parents[2] / "deploy/updater/tests/updater_support.py"
    support_roots, support_markers = _root_bindings(ast.parse(support.read_text(encoding="utf-8"))) if support.exists() else (set(), set())
    for path in sorted(tests):
        if path.name == Path(__file__).name:
            continue
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source)
        imports = {alias.asname or alias.name: alias.name
                   for node in tree.body if isinstance(node, ast.ImportFrom) and node.module == "updater_support"
                   for alias in node.names}
        root_vars, markers = _root_bindings(tree,
            (name for name, original in imports.items() if original in support_roots),
            (name for name, original in imports.items() if original in support_markers))
        for node in ast.walk(tree):
            if not (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_")):
                continue
            decorators = " ".join(ast.unparse(d) for d in node.decorator_list)
            names = {n.id for d in node.decorator_list for n in ast.walk(d) if isinstance(n, ast.Name)}
            skips = any(isinstance(n, ast.If) and _ROOT_ONLY.search(ast.unparse(n.test))
                        and any(isinstance(call, ast.Call) and ast.unparse(call.func) == "pytest.skip"
                                for statement in n.body for call in ast.walk(statement)) for n in ast.walk(node))
            if not (_ROOT_ONLY.search(decorators) or names & root_vars or skips):
                continue
            key = f"{path.relative_to(CI.parents[2]).as_posix()}::{node.name}"
            if not (any(_has_root_marker(d) for d in node.decorator_list) or names & markers):
                problems.append(f"{key}: ohne Marker needs_root")
            elif path.relative_to(CI.parents[2]).as_posix() not in in_ci:
                problems.append(f"{key}: Datei fehlt im root-Schritt der CI")
    return problems


def test_root_only_tests_carry_the_marker_and_run_in_the_root_step():
    """`-m needs_root` wählt nur markierte Tests aus. Ein Test, der ohne root übersprungen wird, aber den Marker nicht
    trägt oder dessen Datei der root-Schritt nicht nennt, läuft in der CI nie."""
    assert not _root_only_tests_without_marker_or_ci_step()


def _write_ci_tests(tmp_path, monkeypatch, files, root_files):
    ci = tmp_path / ".github" / "workflows" / "ci.yml"
    ci.parent.mkdir(parents=True)
    ci.write_text(f"- run: sudo python -m pytest -m needs_root {root_files}\n", encoding="utf-8")
    for name, source in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")
    monkeypatch.setitem(globals(), "CI", ci)


def test_root_guard_rejects_a_skip_variable_named_needs_root(tmp_path, monkeypatch):
    _write_ci_tests(tmp_path, monkeypatch, {"backend/tests/test_owner.py": """
import os
import pytest
needs_root = pytest.mark.skipif(os.geteuid() != 0, reason="braucht root")
@needs_root
def test_owner():
    pass
"""}, "backend/tests/test_owner.py")
    assert any("test_owner.py::test_owner: ohne Marker" in problem
               for problem in _root_only_tests_without_marker_or_ci_step())


@pytest.mark.parametrize("marked, in_ci", [(False, True), (True, False), (True, True)])
def test_root_guard_checks_updater_tests_and_their_helper(tmp_path, monkeypatch, marked, in_ci):
    marker = "pytest.mark.needs_root" if marked else ""
    helper = f"""
import os
import pytest
def can_chown():
    if os.geteuid() != 0:
        return False
    return True
CAN_CHOWN = can_chown()
def needs_root(func):
    skip = pytest.mark.skipif(not CAN_CHOWN, reason="braucht root")
    return {marker + '(' if marker else ''}skip(func){')' if marker else ''}
"""
    _write_ci_tests(tmp_path, monkeypatch, {
        "deploy/updater/tests/updater_support.py": helper,
        "deploy/updater/tests/test_owner.py": "from updater_support import needs_root\n@needs_root\ndef test_owner():\n    pass\n",
    }, "deploy/updater/tests" if in_ci else "backend/tests/test_other.py")
    problems = _root_only_tests_without_marker_or_ci_step()
    if marked and in_ci:
        assert not problems
    else:
        assert any("test_owner.py::test_owner" in problem for problem in problems)


def test_root_guard_allows_checks_that_run_without_root(tmp_path, monkeypatch):
    _write_ci_tests(tmp_path, monkeypatch, {"backend/tests/test_restore.py": """
import os
def test_restore():
    if os.geteuid() != 0:
        assert not os.access("gesperrt.tar.gz", os.R_OK)
"""}, "backend/tests/test_other.py")
    assert not _root_only_tests_without_marker_or_ci_step()
