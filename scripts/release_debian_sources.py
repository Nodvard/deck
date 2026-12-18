"""Debian-Quellpakete für beide Plattformen eines Image-Index in der Registry aufbewahren."""

import hashlib
import json
import lzma
import re
import subprocess
import sys
import time
from email.parser import BytesHeaderParser
from http.client import IncompleteRead
from itertools import groupby
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import quote
from urllib.request import urlopen

MIB = 1024**2
MAX_TOTAL = 6 * 1024 * MIB
SNAPSHOT = "https://snapshot.debian.org"
Checksums = dict[str, tuple[str, int]]


def image_command(platform: str, ref: str, command: str, *args: str) -> bytes:
    result = subprocess.run(
        ["docker", "run", "--rm", "--platform", platform, "--network", "none", "--read-only",
         "--cap-drop", "ALL", "--entrypoint", command, ref, *args],
        check=True, stdout=subprocess.PIPE,
    )
    return result.stdout


def inventory(ref: str, platform: str) -> list[tuple[str, str]]:
    result = image_command(platform, ref, "dpkg-query", "-W",
                           r"--showformat=${db:Status-Status} ${source:Package} ${source:Version}\n")
    # Docker kann denselben Digest nicht immer für beide Plattformen zugleich ablegen.
    subprocess.run(["docker", "image", "rm", ref], check=True)
    packages = set()
    for line in result.decode().splitlines():
        status, _, source = line.partition(" ")
        if status == "installed":
            name, version = source.split()
            if not re.fullmatch(r"[a-z0-9][a-z0-9+.-]*", name) or not re.fullmatch(r"[0-9][a-zA-Z0-9.+:~-]*", version):
                raise ValueError(f"Ungültiges Quellpaket: {name} {version}")
            packages.add((name, version))
    if not packages:
        raise ValueError(f"{ref} ({platform}): keine installierten Debian-Pakete")
    return sorted(packages)


class Downloads:
    def __init__(self):
        self.remaining = MAX_TOTAL

    def fetch(self, url: str, target: Path, limit: int, expected: tuple[str, int] | None = None) -> None:
        if expected is not None:
            if not 0 <= expected[1] <= limit:
                raise ValueError(f"Unzulässige Dateigröße für {target.name}")
            limit = expected[1]
        for attempt in range(4):
            if expected and limit > self.remaining:
                raise ValueError("Gesamtlimit für Debian-Downloads überschritten")
            try:
                digest = hashlib.sha256()
                left = limit
                with urlopen(url, timeout=90) as response, target.open("wb") as out:
                    while chunk := response.read(min(MIB, left + 1, self.remaining + 1)):
                        left -= len(chunk)
                        self.remaining -= len(chunk)
                        if left < 0 or self.remaining < 0:
                            raise ValueError(f"Downloadlimit überschritten bei {target.name}")
                        digest.update(chunk)
                        out.write(chunk)
                if expected and (left or digest.hexdigest() != expected[0]):
                    raise ValueError(f"Abweichung vom Debian-Index für {target.name}")
                return
            except (OSError, IncompleteRead):
                if attempt == 3:
                    raise
                time.sleep(5 * 2**attempt)


def checksums(field: str) -> Checksums:
    result = {}
    for line in field.strip().splitlines():
        digest, size, filename = line.split()
        if not re.fullmatch(r"[a-f0-9]{64}", digest) or filename in result:
            raise ValueError(f"Ungültige SHA256-Angabe für {filename}")
        result[filename] = (digest, int(size))
    return result


def source_index(base: str, keyring: Path, downloads: Downloads, wanted: set[tuple[str, str]]):
    release = keyring.parent / "InRelease"
    downloads.fetch(f"{base}/InRelease", release, 4 * MIB)
    # Nur die von gpgv ausgegebenen, signierten Daten auswerten.
    signed = subprocess.run(
        ["gpgv", "--keyring", str(keyring), "--output", "-", str(release)],
        check=True, stdout=subprocess.PIPE,
    ).stdout
    hashes = checksums(BytesHeaderParser().parsebytes(signed)["SHA256"])
    index = keyring.parent / "Sources.xz"
    path = "main/source/Sources.xz"
    downloads.fetch(f"{base}/{path}", index, 32 * MIB, hashes[path])
    names = {name.encode() for name, _ in wanted}
    with lzma.open(index) as stream:
        for content, lines in groupby(stream, lambda line: line != b"\n"):
            if not content:
                continue
            record = b"".join(lines)
            name = re.search(rb"^Package: (\S+)$", record, re.MULTILINE)
            if name and name[1] in names:
                headers = BytesHeaderParser().parsebytes(record)
                package = (headers["Package"], headers["Version"])
                if package in wanted:
                    yield package, checksums(headers["Checksums-Sha256"])


def trusted_sources(suite: str, days: set[str], keys: bytes, packages: set[tuple[str, str]],
                    downloads: Downloads) -> dict[tuple[str, str], Checksums]:
    # Der Update-Helfer enthält auch Paketstände, die im aktuellen Index schon fehlen.
    mirrors = ["https://deb.debian.org/{archive}"]
    mirrors.extend(f"{SNAPSHOT}/archive/{{archive}}/{day}T235959Z" for day in sorted(days, reverse=True))
    result = {}
    with TemporaryDirectory() as work:
        keyring = Path(work) / "debian.gpg"
        keyring.write_bytes(keys)
        for mirror in mirrors:
            for archive, suffix in (("debian", ""), ("debian-security", "-security"), ("debian", "-updates")):
                base = f"{mirror.format(archive=archive)}/dists/{suite}{suffix}"
                result.update(source_index(base, keyring, downloads, packages - result.keys()))
                if len(result) == len(packages):
                    return result
    raise ValueError(f"Kein signierter Debian-Quellindex für {sorted(packages - result.keys())}")


def download_source(root: Path, name: str, version: str, trusted: Checksums, downloads: Downloads) -> None:
    encoded = quote(version, safe="")
    directory = root / name / encoded
    directory.mkdir(parents=True)
    metadata = directory / "snapshot.json"
    downloads.fetch(f"{SNAPSHOT}/mr/package/{name}/{encoded}/srcfiles?fileinfo=1", metadata, MIB)
    info = json.loads(metadata.read_bytes())
    if (info["package"], info["version"]) != (name, version):
        raise ValueError(f"Falsches Quellpaket für {name} {version}")
    files = {item["name"]: record["hash"] for record in info["result"] for item in info["fileinfo"][record["hash"]]}

    def download(filename: str, limit: int) -> Path:
        key = files.get(filename, "")
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.+_~-]*", filename) or not re.fullmatch(r"[a-f0-9]{40}", key):
            raise ValueError(f"{name} {version}: fehlende oder ungültige Datei {filename}")
        target = directory / filename
        downloads.fetch(f"{SNAPSHOT}/file/{key}", target, limit, trusted[filename])
        with target.open("rb") as stream:
            if hashlib.file_digest(stream, "sha1").hexdigest() != key:
                raise ValueError(f"Falsche Snapshot-Prüfsumme für {filename}")
        return target

    # Die Epoche gehört zur Quellversion, aber nicht zum Debian-Dateinamen.
    descriptor = f"{name}_{version.split(':')[-1]}.dsc"
    dsc = download(descriptor, MIB).read_bytes()
    if dsc.startswith(b"-----BEGIN PGP SIGNED MESSAGE-----"):
        dsc = dsc.partition(b"\n\n")[2]
    headers = BytesHeaderParser().parsebytes(dsc)
    archives = checksums(headers.get("Checksums-Sha256", ""))
    if (headers["Source"], headers["Version"]) != (name, version) or not archives:
        raise ValueError(f"Unpassende oder unvollständige .dsc für {name} {version}")
    if archives != {k: v for k, v in trusted.items() if k != descriptor}:
        raise ValueError(f"Dateiliste der .dsc weicht vom Debian-Index ab: {descriptor}")
    for filename in archives:
        download(filename, MAX_TOTAL)


def archive(image: str, digest: str, root: Path) -> str:
    ref = f"{image}@{digest}"
    downloads = Downloads()
    keys = image_command("linux/amd64", ref, "cat", "/usr/share/keyrings/debian-archive-keyring.gpg")
    platforms = {}
    days = set()
    for platform in ("linux/amd64", "linux/arm64"):
        dates = image_command(
            platform, ref, "python", "-I", "-c",
            "import glob, os, platform, time\n"
            "print(platform.freedesktop_os_release()['VERSION_CODENAME'])\n"
            "for path in glob.glob('/var/lib/dpkg/info/*.list'):\n"
            "    print(time.strftime('%Y%m%d', time.gmtime(os.stat(path).st_mtime)))",
        )
        suite, *installed = dates.decode().splitlines()
        days.update(installed)
        platforms[platform] = inventory(ref, platform)
    packages = set().union(*platforms.values())
    trusted = trusted_sources(suite, days, keys, packages, downloads)
    for name, version in sorted(packages):
        print(f"Debian: {name} {version}", flush=True)
        download_source(root, name, version, trusted[name, version], downloads)
    manifest = {"image": ref, "platforms": platforms}
    (root / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    tag = f"{image}:debian-{digest.removeprefix('sha256:')}"
    with TemporaryDirectory() as work:
        metadata = Path(work) / "build.json"
        subprocess.run(
            ["docker", "buildx", "build", "--push", "--tag", tag, "--metadata-file", str(metadata), "-f", "-", str(root)],
            input="FROM scratch\nCOPY . /\n", text=True, check=True,
        )
        return json.loads(metadata.read_bytes())["containerimage.digest"]


def write_binding(path: Path, image: str, digest: str, source_digest: str) -> None:
    if not all(re.fullmatch(r"sha256:[a-f0-9]{64}", value) for value in (digest, source_digest)):
        raise ValueError("Ungültiger Image- oder Archiv-Digest")
    path.write_bytes(f"{image}@{digest}\n{image}@{source_digest}\n".encode())


def verified_archive(image: str, digest: str, version_tag: str) -> str:
    tag = f"{image}:debian-{digest.removeprefix('sha256:')}"
    result = subprocess.run(
        ["docker", "buildx", "imagetools", "inspect", tag, "--format", "{{json .Manifest}}"],
        check=True, stdout=subprocess.PIPE, text=True,
    )
    source_digest = json.loads(result.stdout)["digest"]
    with TemporaryDirectory() as work:
        binding = Path(work) / "debian-sources.txt"
        write_binding(binding, image, digest, source_digest)
        subprocess.run([
            "gh", "attestation", "verify", str(binding), "--repo", "nodvard/deck",
            "--signer-workflow", "nodvard/deck/.github/workflows/release.yml",
            "--source-ref", f"refs/tags/{version_tag}", "--deny-self-hosted-runners",
        ], check=True, stdout=sys.stderr)
    return f"{image}@{source_digest}"


if __name__ == "__main__":
    if sys.argv[1] == "--verify":
        print(verified_archive(*sys.argv[2:]))
    else:
        image, digest, binding = sys.argv[1:]
        with TemporaryDirectory() as output:
            write_binding(Path(binding), image, digest, archive(image, digest, Path(output)))
