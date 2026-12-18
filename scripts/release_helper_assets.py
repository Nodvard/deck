#!/usr/bin/env python3
"""Compose-Dateien fürs GitHub-Release mit geprüften Digests und dem Text dazu erzeugen."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
COMPOSE = REPO_ROOT / "deploy" / "compose.standalone-mit-helfer.yml"
NOTES_DIR = REPO_ROOT / "docs" / "release-notes"

COMPOSE_NAME = "compose.standalone-mit-helfer.yml"
DOCK_COMPOSE_NAME = "compose.nodvard-dock.yml"
SECTION_NAME = "helper-digest.md"
NOTES_NAME = "release-notes.md"
TITLE_NAME = "release-title.txt"
INSTALLER_NAME = "install-proxmox-lxc.sh"

MARKER = "<!-- nodvard-helper-digest -->"
MARKER_END = "<!-- /nodvard-helper-digest -->"
DOCK_ROW_RE = re.compile(r"^\| dock \| `([^`\r\n]+)` \|", re.MULTILINE)

_NUM = r"(0|[1-9][0-9]{0,8})"
VERSION_RE = re.compile(rf"{_NUM}\.{_NUM}\.{_NUM}", re.ASCII)
DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}", re.ASCII)
IMAGE_RE = re.compile(r"[a-z0-9]+(\.[a-z0-9-]+)*(:[0-9]+)?(/[a-z0-9]+([._-][a-z0-9]+)*)+", re.ASCII)
REPOSITORY_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", re.ASCII)


class AssetError(Exception):
    """Abgelehnt; die Meldung sagt warum (Exit-Code 1)."""


def pin_compose(text: str, image: str, digest: str, *, tag_pattern: str = "1", filename: str = COMPOSE_NAME) -> str:
    """Ersetzt die einzige passende Image-Zeile durch die Referenz per Digest."""
    tagged = re.compile(rf"image: {re.escape(image)}:{tag_pattern}")
    lines = text.splitlines(keepends=True)
    hits = [i for i, line in enumerate(lines) if tagged.fullmatch(line.strip())]
    if len(hits) != 1:
        raise AssetError(f"In {filename} muss {image} genau einmal mit passendem Tag stehen ({len(hits)} gefunden).")
    line = lines[hits[0]]
    indent = line[: len(line) - len(line.lstrip())]
    ending = line[len(line.rstrip("\r\n")):]
    lines[hits[0]] = f"{indent}image: {image}@{digest}{ending}"
    return "".join(lines)


def section(version: str, image: str, digest: str, *, images: tuple[tuple[str, str, str], ...] = (),
            repository: str = "nodvard/deck") -> str:
    part = (
        f"{MARKER}\n"
        "## Update-Helfer / Update helper\n\n"
        f"`{image}@{digest}` (Version {version})\n\n"
        f"Die Datei `{COMPOSE_NAME}` an diesem Release nennt genau diesen Helfer. Vergleichen kannst du den Digest mit "
        f"`docker buildx imagetools inspect {image}:{version}` (Zeile „Digest“).\n\n"
        f"The file `{COMPOSE_NAME}` attached to this release pins exactly this helper. Compare the digest with "
        f"`docker buildx imagetools inspect {image}:{version}` (line “Digest”).\n"
    )
    if images:
        published = (*images, ("updater", image, digest))
        names = "|".join(name for name, _, _ in published)
        part += "\n## Bausteinlisten und Herkunft / Components and provenance\n\n"
        part += f"SPDX-JSON und CycloneDX: `<{names}>-linux-<amd64|arm64>.spdx.json` / `.cdx.json`.\n\n"
        part += "| Image | Digest | SLSA-Attestation |\n|---|---|---|\n"
        for name, source, sha in published:
            url = f"https://github.com/{repository}/releases/download/v{version}/{name}.sigstore.json"
            part += f"| {name} | `{source}@{sha}` | [{name}.sigstore.json]({url}) |\n"
        part += "\nHerkunft lesen und prüfen / Inspect and verify provenance:\n\n```bash\n"
        for name, source, sha in published:
            if name == "pelican":
                part += f"docker buildx imagetools inspect {source}:{version}\n"
            part += f"docker buildx imagetools inspect {source}@{sha} --format '{{{{ json .Provenance }}}}'\n"
            part += (f"gh attestation verify oci://{source}@{sha} --repo {repository} "
                     f"--signer-workflow {repository}/.github/workflows/release.yml --source-ref refs/tags/v{version}\n")
        part += ("```\n\nBuildx hängt SBOM und SLSA-Provenance zusätzlich an jedes Image. "
                 "Buildx also attaches SBOM and SLSA provenance to each image.\n")
    return part + f"{MARKER_END}\n"


def notes(version: str, part: str, notes_dir: Path = NOTES_DIR) -> tuple[str, str]:
    """Titel und Text eines neuen Entwurfs aus `docs/release-notes/<version>.md`; ohne die Datei nur Titel und Abschnitt."""
    path = notes_dir / f"{version}.md"
    title = f"Nodvard Deck {version}"
    if not path.is_file():
        return title, part
    body = path.read_text(encoding="utf-8")
    first, _, rest = body.partition("\n")
    if first.startswith("# "):
        title, body = first[2:].strip() or title, rest
    return title, f"{body.strip()}\n\n{part}"


def merge(existing: str, part: str) -> str:
    """Der Text eines vorhandenen Entwurfs oder Releases mit `part` statt seines Abschnitts, sonst am Ende; der Rest bleibt."""
    starts, ends = existing.count(MARKER), existing.count(MARKER_END)
    if starts == ends == 0:
        kept = existing.rstrip()
        return f"{kept}\n\n{part}" if kept else part
    start = existing.find(MARKER)
    end = existing.find(MARKER_END, start)
    if starts != 1 or ends != 1 or end < 0:
        # Was nach einer kaputten Markierung steht, kann von Hand geschrieben sein: lieber nichts ändern.
        raise AssetError(
            f"Im Text des Releases steht der Abschnitt „{MARKER}“ … „{MARKER_END}“ nicht genau einmal vollständig. "
            "Bitte den Text auf GitHub von Hand richten und den Job neu starten."
        )
    return existing[:start] + part.rstrip("\n") + existing[end + len(MARKER_END):]


def dock_attached(release: dict) -> bool:
    return any(asset["name"] == DOCK_COMPOSE_NAME for asset in release["assets"])


def merge_release(release: dict, part: str) -> str:
    existing = release["body"]
    body = merge(existing, part)
    old_section = existing.partition(MARKER)[2].partition(MARKER_END)[0]
    old_dock = DOCK_ROW_RE.findall(old_section)
    if (old_dock or dock_attached(release)) and (len(old_dock) != 1 or old_dock != DOCK_ROW_RE.findall(part)):
        raise AssetError(
            "Der Dock-Digest im Release fehlt oder weicht vom neuen Build ab. "
            "Für den neuen Build ein neues Release anlegen."
        )
    return body


def _check(version: str, image: str, digest: str) -> None:
    if VERSION_RE.fullmatch(version) is None:
        raise AssetError(f"Keine fertige Version: {version!r}.")
    if IMAGE_RE.fullmatch(image) is None:
        raise AssetError(f"Kein Image-Name: {image!r}.")
    if DIGEST_RE.fullmatch(digest) is None:
        raise AssetError(f"Kein Digest der Form sha256:<64 Hex-Zeichen>: {digest!r}.")


def write_files(version: str, image: str, digest: str, out: Path, *,
                images: tuple[tuple[str, str, str], ...] = (), repository: str = "nodvard/deck",
                dock_compose: Path | None = None) -> None:
    _check(version, image, digest)
    for _, source, sha in images:
        _check(version, source, sha)
    if REPOSITORY_RE.fullmatch(repository) is None:
        raise AssetError(f"Kein GitHub-Repository: {repository!r}.")
    compose_files = {COMPOSE_NAME: pin_compose(COMPOSE.read_text(encoding="utf-8"), image, digest)}
    if dock_compose is not None:
        dock = next(((source, sha) for name, source, sha in images if name == "dock"), None)
        if dock is None:
            raise AssetError("Für die Dock-Compose-Datei fehlen Image und Digest.")
        compose_files[DOCK_COMPOSE_NAME] = pin_compose(
            dock_compose.read_text(encoding="utf-8"), *dock,
            tag_pattern=rf"(?:{VERSION_RE.pattern}|\$\{{NODVARD_DOCK_VERSION:-{VERSION_RE.pattern}\}})",
            filename=str(dock_compose),
        )
    part = section(version, image, digest, images=images, repository=repository)
    installer = (REPO_ROOT / "deploy" / INSTALLER_NAME).read_text(encoding="utf-8")
    compose = (REPO_ROOT / "deploy/compose.standalone.yml").read_bytes()
    installer, count = re.subn(r'^readonly COMPOSE_SHA256="[0-9a-f]{64}"$',
                             f'readonly COMPOSE_SHA256="{hashlib.sha256(compose).hexdigest()}"', installer, flags=re.MULTILINE)
    if count != 1:
        raise AssetError("Im Proxmox-Skript fehlt die Compose-Prüfsumme.")
    start = installer.index('release_url="')
    end = installer.index('compose_url="', start)
    installer = installer[:start] + f'version="{version}"\n' + installer[end:]
    installer_sha = hashlib.sha256(installer.encode()).hexdigest()
    part = part.replace(MARKER_END, f"## Proxmox\n\nSHA256 von `{INSTALLER_NAME}` für Version {version}:\n\n`{installer_sha}`\n\n{MARKER_END}")
    title, body = notes(version, part)
    out.mkdir(parents=True, exist_ok=True)
    (out / INSTALLER_NAME).write_bytes(installer.encode())
    for filename, compose in compose_files.items():
        (out / filename).write_text(compose, encoding="utf-8")
    (out / SECTION_NAME).write_text(part, encoding="utf-8")
    (out / NOTES_NAME).write_text(body, encoding="utf-8")
    (out / TITLE_NAME).write_text(title + "\n", encoding="utf-8")


USAGE = """\
files schreibt install-proxmox-lxc.sh (auf die Version festgelegt, Prüfsumme im Release-Text),
compose.standalone-mit-helfer.yml (die Datei aus deploy/, nur das Image des Helfers per Digest statt :1),
helper-digest.md (Abschnitt mit dem Digest), release-notes.md (docs/release-notes/<version>.md ohne die Überschrift, dazu
der Abschnitt) und release-title.txt, die beiden letzten nur für einen neuen Entwurf. merge setzt den Abschnitt in den Text
eines vorhandenen Entwurfs oder Releases: genau an die Stelle des älteren Abschnitts, sonst ans Ende; der übrige Text bleibt.
Mit --dock-compose schreibt files zusätzlich compose.nodvard-dock.yml mit dem Digest aus --dock-digest.
Mit merge --release-json wird ein bereits festgelegter Dock-Digest geprüft, auch in Entwürfen.
"""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0], epilog=USAGE,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    files = commands.add_parser("files")
    files.add_argument("--version", required=True)
    files.add_argument("--image", required=True)
    files.add_argument("--digest", required=True)
    files.add_argument("--out", required=True, type=Path)
    files.add_argument("--deck-image")
    files.add_argument("--deck-digest")
    files.add_argument("--dock-image")
    files.add_argument("--dock-digest")
    files.add_argument("--pelican-image")
    files.add_argument("--pelican-digest")
    files.add_argument("--dock-compose", type=Path)
    files.add_argument("--repository", default="nodvard/deck")
    combine = commands.add_parser("merge")
    current = combine.add_mutually_exclusive_group(required=True)
    current.add_argument("--existing", type=Path)
    current.add_argument("--release-json", type=Path)
    combine.add_argument("--section", required=True, type=Path)
    combine.add_argument("--out", required=True, type=Path)
    combine.add_argument("--dock-asset-status", action="store_true", help="Mit --release-json: present oder missing ausgeben.")
    args = parser.parse_args(argv)
    try:
        if args.command == "files":
            images = []
            for name in ("deck", "dock", "pelican"):
                image, digest = getattr(args, f"{name}_image"), getattr(args, f"{name}_digest")
                if image is not None or digest is not None:
                    if not image or not digest:
                        raise AssetError(f"Für {name} fehlen Image oder Digest.")
                    images.append((name, image, digest))
            write_files(args.version, args.image, args.digest, args.out, images=tuple(images), repository=args.repository,
                        dock_compose=args.dock_compose)
        else:
            if args.dock_asset_status and args.release_json is None:
                parser.error("--dock-asset-status braucht --release-json.")
            part = args.section.read_text(encoding="utf-8")
            if not (part.startswith(MARKER) and part.rstrip("\n").endswith(MARKER_END)):
                raise AssetError(f"{args.section} ist kein Abschnitt aus „files“.")
            if args.release_json is not None:
                release = json.loads(args.release_json.read_bytes())
                body = merge_release(release, part)
            else:
                # Die Zeilenenden des Editors bleiben erhalten; das letzte \n stammt von `gh --jq`.
                existing = args.existing.read_bytes().decode("utf-8").removesuffix("\n")
                body = merge(existing, part)
            args.out.write_bytes(body.encode("utf-8"))
            if args.dock_asset_status:
                print("present" if dock_attached(release) else "missing")
    except (AssetError, OSError, json.JSONDecodeError) as exc:
        print(f"Abgelehnt: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
