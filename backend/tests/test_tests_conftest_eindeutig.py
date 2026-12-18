"""Kein Test importiert `conftest` direkt (der Name ist mehrdeutig, siehe _wurzel_conftest.py)."""
import ast
import sys
from pathlib import Path

from _wurzel_conftest import wurzel_conftest

TESTS = Path(__file__).parent


def _imports_conftest(source: str) -> bool:
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            if any(alias.name.split(".")[0] == "conftest" for alias in node.names):
                return True
        elif (
            isinstance(node, ast.ImportFrom) and node.level == 0
            and node.module and node.module.split(".")[0] == "conftest"
        ):
            return True
    return False


def test_import_check_handles_combined_imports_and_strings():
    assert _imports_conftest("import sys, conftest as setup")
    assert _imports_conftest("from conftest import setup")
    assert not _imports_conftest('example = """\nimport conftest\n"""')
    assert not _imports_conftest("from .conftest import setup")


def test_no_test_imports_conftest_by_name():
    funde = [
        str(datei.relative_to(TESTS))
        for datei in TESTS.rglob("*.py")
        if _imports_conftest(datei.read_text(encoding="utf-8"))
    ]
    assert funde == []


def test_root_conftest_is_available_without_its_module_name(request, monkeypatch, fake_probe):
    # Eine conftest.py aus einem Unterordner kann diesen Eintrag verdrängen.
    monkeypatch.delitem(sys.modules, "conftest", raising=False)

    assert wurzel_conftest(request.config).FAKE_PROBE is fake_probe
