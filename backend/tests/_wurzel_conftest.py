"""Findet die Wurzel-conftest unter den von pytest registrierten Plugins anhand ihres Dateipfads."""
from pathlib import Path

_DATEI = Path(__file__).with_name("conftest.py").resolve()


def wurzel_conftest(config):
    for modul in config.pluginmanager.get_plugins():
        datei = getattr(modul, "__file__", None)
        if datei and Path(datei).resolve() == _DATEI:
            return modul
    raise LookupError(f"{_DATEI} ist nicht geladen")
