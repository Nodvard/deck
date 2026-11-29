"""Herkunft der laufenden Installation (Image ohne Tag, Version, Ausgabe und Art) aus einer Datei, die beim Bauen bzw.
Installieren angelegt wird. Nur Standardbibliothek, weil das Modul auch beim Bauen des Images läuft."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

from .edition import EDITIONS

# Bewusst eine Datei im Image statt `ENV` im Dockerfile: Docker übernimmt die ENV eines Images in die Einstellungen
# jedes Containers. Wer einen Container mit dessen Einstellungen neu anlegt und nur das Image tauscht (Portainer
# "Recreate", klonende Update-Helfer), nähme sonst die alte Version mit.
PATH = Path("/app/image-info.json")
"""Ort der Datei im Image (`{"image": ..., "version": ..., "edition": ...}`, `deploy/Dockerfile`). Ein selbst gebautes Image ohne die
Build-Argumente hat keine. Eine Installation ohne Docker setzt `NODVARD_DECK_IMAGE_INFO_PATH` auf ihre `install-info.json`."""

IMAGE = "image"
NATIVE = "native"
KINDS = (IMAGE, NATIVE)
"""Art der Installation im Feld `kind`: Docker-Image oder direkt unter systemd. Fehlt das Feld, ist es ein Image."""

FIELDS = ("image", "version", "edition", "kind")
BUILD_FIELDS = ("image", "version", "edition")
"""Was `main` beim Bauen des Images aus den Build-Argumenten übernimmt. Ein Image schreibt nie `kind`."""
MAX_BYTES = 4096
MAX_VALUE_LENGTH = 200


def clean(value: Any) -> str | None:
    """Text ohne Leerraum am Rand. Kein Text, leer, zu lang oder mit Steuerzeichen -> `None`."""
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value or len(value) > MAX_VALUE_LENGTH or not value.isprintable():
        return None
    return value


def read(path: Path | str = PATH) -> dict[str, str]:
    """Inhalt der Datei (nur gültige Angaben aus `FIELDS`) oder `{}` (fehlt, zu groß, kein JSON, kein Objekt): nie ein
    Fehler beim Start. `config.Settings` liest sie hinter einer ausdrücklich gesetzten Umgebungsvariable."""
    try:
        with open(path, "rb") as fh:
            raw = fh.read(MAX_BYTES + 1)
    except OSError:
        return {}
    if len(raw) > MAX_BYTES:
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    info = {key: value for key in FIELDS if (value := clean(data.get(key))) is not None}
    if info.get("kind") not in (None, *KINDS):
        del info["kind"]
    return info


def write(
    path: Path | str, *, image: str | None, version: str | None, edition: str | None = None, kind: str | None = None,
) -> bool:
    """Schreibt die Datei mit den nicht leeren Angaben. Ohne Angaben keine Datei (`False`)."""
    if kind is not None and kind not in KINDS:
        raise ValueError(f"unbekannte Art der Installation: {kind!r}")
    given = (("image", image), ("version", version), ("edition", edition), ("kind", kind))
    info = {key: value for key, raw in given if (value := clean(raw)) is not None}
    if not info:
        return False
    Path(path).write_text(json.dumps(info, ensure_ascii=False) + "\n", encoding="utf-8")
    return True


def main(argv: list[str] | None = None) -> int:
    """Beim Bauen des Images: `python -m nodvard_deck.image_info [PFAD]`, mit `IMAGE` (z. B. `ghcr.io/nodvard/deck`),
    `VERSION` (z. B. `0.6.0-rc1`) und `EDITION` (`deck` oder `dock`) aus den Build-Argumenten. Eine gesetzte, aber
    unbrauchbare Angabe bricht den Build ab."""
    args = sys.argv[1:] if argv is None else argv
    path = Path(args[0]) if args else PATH
    given = {key: os.environ.get(key.upper(), "") for key in BUILD_FIELDS}
    bad = [key.upper() for key, value in given.items() if value.strip() and clean(value) is None]
    if bad:
        print(f"image-info: unbrauchbare Angabe in {', '.join(bad)} (zu lang oder mit Steuerzeichen).", file=sys.stderr)
        return 1
    edition = given["edition"].strip()
    if edition and edition not in EDITIONS:
        print(f"image-info: unbekannte Ausgabe in EDITION, erlaubt: {', '.join(EDITIONS)}.", file=sys.stderr)
        return 1
    if write(path, image=given["image"], version=given["version"], edition=edition):
        print(f"image-info: {path} geschrieben.")
    else:
        print("image-info: keine Angaben (selbst gebautes Image), keine Datei.")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
