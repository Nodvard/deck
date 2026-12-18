"""Hilfsskripte der Module für root-Befehle (`root_helper` im Manifest), gelesen ohne den Code des Moduls zu
importieren."""

from __future__ import annotations

import hashlib
import logging
import stat
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from nodvard_sdk import root_helper_path

from .discovery import DiscoveredExtension

logger = logging.getLogger("nodvard_deck.ext")

MAX_HELPER_BYTES = 68 * 1024
"""Maximale Rohgröße je Hilfsskript. Die Einrichtung prüft zusätzlich die Länge des gesamten Befehls."""
SHEBANG = "#!/bin/sh"
_ALLOWED_BYTES = frozenset(range(0x20, 0x7F)) | {0x0A, 0x09}
"""Druckbares ASCII, Zeilenumbruch und Tabulator; kein CR (mit Windows-Zeilenenden liefe das Skript auf dem Server
nicht), kein NUL."""


@dataclass(frozen=True)
class RootHelperFile:
    """Ein geprüftes Hilfsskript, wie es auf den Server käme."""

    ext_id: str
    ext_name: str
    """Anzeigename des Moduls (für Texte wie „Hilfsskript für …“)."""
    version: int
    install_path: str
    """Ort auf dem Server, z. B. `/usr/local/lib/nodvard-deck/<id>-root`."""
    text: str
    sha256: str
    calls_any_version: bool = False
    """Das Modul ruft auch eine ältere Fassung auf dem Server auf (`RootHelperSpec.calls_any_version`)."""
    sudo_fallback: bool = True
    """Ohne sein Skript nimmt das Modul die volle sudo-Regel (`RootHelperSpec.sudo_fallback`)."""
    features_since: dict[str, int] = field(default_factory=dict)
    """Welche Funktionen eine bestimmte Fassung brauchen (`RootHelperSpec.features_since`)."""


def _reject(ext_id: str, reason: str) -> None:
    logger.warning("root_helper_rejected ext=%s reason=%s", ext_id, reason)


def _has_symlink(base: Path, relative: str) -> bool:
    current = base
    for part in PurePosixPath(relative).parts:
        current = current / part
        if current.is_symlink():
            return True
    return False


# Ein Modul mit root-Bedarf bringt ein festes POSIX-sh-Skript mit, das neben `extension.toml` liegt; die Einrichtung
# legt es root-eigen auf den Server und erlaubt dem Server-Benutzer per sudo genau dieses Skript statt `ALL`. Weil der
# Text als root läuft, prüft der Kern die Datei streng; ist etwas nicht in Ordnung, gibt es für dieses Modul kein
# Hilfsskript (eine Zeile im Protokoll), das Laden des Moduls scheitert daran nie. Name und Ort auf dem Server kommen
# aus dem SDK (`root_helper_path`), nie aus dem Modul.
def read_root_helper(discovered: DiscoveredExtension) -> RootHelperFile | None:
    """Das Hilfsskript eines entdeckten Moduls oder `None` (keins angegeben, oder die Datei ist nicht in Ordnung)."""
    manifest = discovered.manifest
    spec = manifest.root_helper if manifest is not None else None
    if manifest is None or spec is None:
        return None
    ext_id = manifest.id
    if discovered.source != "bundled":
        # Bei pip-Paketen ist `source_path` der Wurzelordner der Distribution, eine Ordnergrenze wäre dort schwach.
        _reject(ext_id, "nur mitgelieferte Module dürfen ein Hilfsskript mitbringen")
        return None
    base = discovered.source_path
    path = base / spec.file
    try:
        if _has_symlink(base, spec.file):
            _reject(ext_id, "Pfad enthält einen symbolischen Link")
            return None
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode):
            _reject(ext_id, "keine normale Datei")
            return None
        if not path.resolve(strict=True).is_relative_to(base.resolve(strict=True)):
            _reject(ext_id, "Datei liegt außerhalb des Modulordners")
            return None
        if info.st_size > MAX_HELPER_BYTES:
            _reject(ext_id, "Datei ist zu groß")
            return None
        raw = path.read_bytes()
    except OSError as exc:
        _reject(ext_id, f"Datei nicht lesbar ({type(exc).__name__})")
        return None
    if len(raw) > MAX_HELPER_BYTES:
        _reject(ext_id, "Datei ist zu groß")
        return None
    if not raw or any(byte not in _ALLOWED_BYTES for byte in raw):
        _reject(ext_id, "nur druckbares ASCII mit LF-Zeilenenden erlaubt")
        return None
    text = raw.decode("ascii")
    lines = text.split("\n")
    if not text.endswith("\n") or lines[0] != SHEBANG:
        _reject(ext_id, f"erste Zeile muss {SHEBANG!r} sein, letzte Zeile mit Zeilenumbruch enden")
        return None
    version_lines = [line for line in lines if line.startswith("HELPER_VERSION=")]
    if version_lines != [f"HELPER_VERSION={spec.version}"]:
        _reject(ext_id, "genau eine Zeile HELPER_VERSION=<Version aus dem Manifest> erwartet")
        return None
    try:
        install_path = root_helper_path(ext_id)
    except ValueError:
        _reject(ext_id, "Kennung taugt nicht für den Ort auf dem Server")
        return None
    return RootHelperFile(
        ext_id=ext_id,
        ext_name=manifest.name,
        version=spec.version,
        install_path=install_path,
        text=text,
        sha256=hashlib.sha256(raw).hexdigest(),
        calls_any_version=spec.calls_any_version,
        sudo_fallback=spec.sudo_fallback,
        features_since=spec.features_since,
    )
