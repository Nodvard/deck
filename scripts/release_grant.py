#!/usr/bin/env python3
"""Schlüssel anlegen und Releases für den Update-Helfer signieren.

    python scripts/release_grant.py key --out <Ordner>                    # einmalig: Schlüssel current und next
    python scripts/release_grant.py sign v0.12.0 --key <current.pem> --expect-digest sha256:<aus release.yml> [--upload]
    python scripts/release_grant.py promote-pelican v0.15.2 --grant-dir <Ordner>

`sign` fragt den Digest bei ghcr.io ab und signiert nur, wenn er dem Digest aus dem Lauf von `release.yml` gleicht
(`--trust-registry` verzichtet auf diesen Vergleich). Es baut die Freigabe, lässt sie von der Prüfung des Helfers
gegenlesen und legt `freigabe.json` und `freigabe.json.sig` ab; mit `--upload` hängt `gh` beide an den Entwurf des
Releases. Läuft nur auf dem Rechner des Projektinhabers, nie in der CI: der private Schlüssel verlässt ihn nicht.
"""

from __future__ import annotations

import argparse
import getpass
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from urllib.error import HTTPError

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "deploy" / "updater"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from nodvard_deck_updater import ed25519, policy, trust  # noqa: E402
from release_newest import tag_versions  # noqa: E402

REGISTRY = "ghcr.io"
REPOSITORY = policy.REPOSITORY.removeprefix(f"{REGISTRY}/")
# gh vergleicht den Workflow mit der Schreibweise im Sigstore-Zertifikat, also mit dem Repo-Namen auf GitHub.
SIGNER_WORKFLOW = "Nodvard/deck/.github/workflows/release.yml"
PELICAN_IMAGE = "ghcr.io/nodvard/deck-pelican"
PELICAN_GRANT_NAME = "freigabe-pelican.json"
ASSET_HOSTS = {"github.com", "objects.githubusercontent.com", "release-assets.githubusercontent.com"}
GRANT_NAME = "freigabe.json"
SIG_NAME = "freigabe.json.sig"
VALID_S = 90 * 24 * 3600
TIMEOUT_S = 15
PELICAN_LOCK_TIMEOUT_S = 60
PELICAN_LOCK_NAME = "nodvard-deck-pelican-stable"
PELICAN_LOCK_ERROR = "Pelican-stable ist auf diesem Rechner gesperrt. Versuche es später erneut."
MAX_BODY_BYTES = 1024 * 1024
MIN_PASSWORD = 12
ACCEPT = "application/vnd.oci.image.index.v1+json, application/vnd.oci.image.manifest.v1+json"
TAG_RE = re.compile(rf"v({policy.VERSION_RE.pattern})", re.ASCII)


class GrantError(Exception):
    """Abgelehnt; die Meldung sagt warum und was zu tun ist (Exit-Code 1)."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        fp.close()
        raise GrantError("Weiterleitungen von ghcr.io werden nicht verfolgt.")


class _ReleaseRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        url = urllib.parse.urlsplit(newurl)
        if url.scheme != "https" or url.hostname not in ASSET_HOSTS or url.port not in (None, 443) or url.username is not None:
            fp.close()
            raise GrantError("Die öffentliche Freigabe leitet an eine unbekannte Adresse weiter.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _crypto():
    try:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ed25519 as crypto_ed25519
    except ImportError:
        raise GrantError("Dafür fehlt das Paket „cryptography“ (pip install cryptography).") from None
    return serialization, crypto_ed25519


def version_of(tag: str) -> str:
    match = TAG_RE.fullmatch(tag)
    if match is None:
        raise GrantError(f"„{tag}“ ist kein Tag einer fertigen Version (etwa v0.12.0); Vorabversionen bekommen keine "
                         "Freigabe.")
    return match.group(1)


def _get(url: str, headers: dict[str, str]) -> tuple[bytes, dict[str, str]]:
    if urllib.parse.urlsplit(url).hostname != REGISTRY:
        raise GrantError(f"Nur {REGISTRY} wird gefragt, nicht {url}.")
    request = urllib.request.Request(url, headers={"User-Agent": "nodvard-release", **headers})
    opener = urllib.request.build_opener(_NoRedirect())
    with opener.open(request, timeout=TIMEOUT_S) as response:
        body = response.read(MAX_BODY_BYTES + 1)
        found = {key.lower(): value for key, value in response.headers.items()}
    if len(body) > MAX_BODY_BYTES:
        raise GrantError("Antwort von ghcr.io zu groß.")
    return body, found


def _registry_manifest(version: str, image: str, *, missing_ok: bool = False) -> tuple[bytes, str] | None:
    repository = image.removeprefix(f"{REGISTRY}/")
    query = urllib.parse.urlencode({"scope": f"repository:{repository}:pull", "service": REGISTRY})
    try:
        raw, _ = _get(f"https://{REGISTRY}/token?{query}", {})
        token = json.loads(raw).get("token")
        try:
            body, headers = _get(f"https://{REGISTRY}/v2/{repository}/manifests/{version}",
                                 {"Authorization": f"Bearer {token}", "Accept": ACCEPT})
        except HTTPError as exc:
            if missing_ok and exc.code == 404:
                exc.close()
                return None
            raise
    except (OSError, ValueError, AttributeError) as exc:
        raise GrantError(f"ghcr.io kennt {repository}:{version} nicht oder antwortet nicht ({exc}). Ist das Paket "
                         "öffentlich und das Image schon gebaut?") from None
    digest = "sha256:" + hashlib.sha256(body).hexdigest()
    named = headers.get("docker-content-digest")
    if named is not None and named != digest:
        raise GrantError(f"ghcr.io nennt {named}, das Manifest hat aber {digest}. Nichts signiert.")
    return body, digest


def registry_digest(version: str, *, image: str = policy.REPOSITORY) -> str:
    """Der Digest hinter einem Versions-Tag, berechnet wie in der Update-Suche."""
    manifest = _registry_manifest(version, image)
    assert manifest is not None
    return manifest[1]


def expected_digest(value: str | None, trust_registry: bool) -> str | None:
    """Der Digest aus `--expect-digest`; ohne ihn geht es nur mit `--trust-registry`."""
    if trust_registry:
        if value is not None:
            raise GrantError("--expect-digest und --trust-registry schließen sich aus.")
        return None
    if value is None:
        raise GrantError("Den erwarteten Digest mit --expect-digest sha256:… angeben. Er steht im Lauf von "
                         "release.yml, Job image, Schritt „Bauen und veroeffentlichen“, Abschnitt „Digest“.")
    if not policy.is_digest(value):
        raise GrantError(f"„{value}“ ist kein Digest. Erwartet: sha256: und 64 Hex-Zeichen in Kleinbuchstaben.")
    return value


def checked_digest(version: str, expected: str | None, *, image: str = policy.REPOSITORY) -> str:
    """Der Digest von ghcr.io; mit `expected` nur, wenn beide gleich sind."""
    digest = registry_digest(version, image=image)
    if expected is not None and digest != expected:
        raise GrantError(f"ghcr.io liefert für {version} {digest}, aus release.yml erwartet war {expected}. Nichts "
                         f"signiert. Erst prüfen, ob der erwartete Wert aus dem Lauf zu v{version} stammt (bei "
                         "mehreren Versuchen aus dem letzten). Stimmt er, zeigt ghcr.io auf ein Image, das dieser Lauf "
                         "nicht gebaut hat: nicht signieren, sondern herausfinden, wer das Tag zuletzt gesetzt hat.")
    return digest


def verify_attestation(version: str, digest: str, *, image: str = policy.REPOSITORY) -> None:
    options = {"check": False, "capture_output": True, "text": True, "encoding": "utf-8", "errors": "replace",
               "timeout": 60}
    try:
        help_result = subprocess.run(["gh", "attestation", "verify", "--help"], **options)
        if help_result.returncode != 0:
            raise GrantError("„gh attestation verify“ ist nicht verfügbar, die Herkunft ließ sich nicht prüfen. "
                             "Nichts signiert. Eine aktuelle GitHub CLI installieren oder ohne --verify-attestation "
                             "signieren.")
        command = ["gh", "attestation", "verify", f"oci://{image}@{digest}", "--repo", REPOSITORY,
                   "--signer-workflow", SIGNER_WORKFLOW,
                   "--source-ref", f"refs/tags/v{version}", "--deny-self-hosted-runners"]
        done = subprocess.run(command, **options)
    except FileNotFoundError:
        raise GrantError("„gh“ fehlt, die Herkunft ließ sich nicht prüfen. Nichts signiert. Die GitHub CLI "
                         "installieren oder ohne --verify-attestation signieren.") from None
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GrantError(f"Herkunft ließ sich nicht prüfen: {exc}. Nichts signiert.") from None
    if done.returncode != 0:
        raise GrantError(f"Herkunftsprüfung fehlgeschlagen (gh {done.returncode}). Nichts signiert.\n"
                         f"{done.stdout}{done.stderr}")
    print(f"Herkunft geprüft: {image}@{digest}, Release-Workflow zu v{version}.")


def build_grant(version: str, digest: str, key_id: str, now: int) -> dict[str, object]:
    return {"fmt": policy.GRANT_FORMAT, "repo": policy.REPOSITORY, "version": version, "digest": digest,
            "key_id": key_id, "issued_at": now, "expires_at": now + VALID_S}


def load_private_key(path: Path, password: bytes):
    serialization, crypto_ed25519 = _crypto()
    try:
        key = serialization.load_pem_private_key(path.read_bytes(), password=password)
    except (OSError, ValueError, TypeError) as exc:
        raise GrantError(f"Schlüssel {path} ließ sich nicht öffnen (falsches Passwort?): {exc}") from None
    if not isinstance(key, crypto_ed25519.Ed25519PrivateKey):
        raise GrantError(f"{path} ist kein Ed25519-Schlüssel.")
    return key


def _raw_public(key) -> bytes:
    serialization, _ = _crypto()
    return key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


def sign(tag: str, key, *, digest: str, now: int, keys: tuple[trust.TrustedKey, ...] = trust.TRUSTED_KEYS,
         image: str = policy.REPOSITORY,
         ) -> tuple[bytes, str]:
    """Freigabe und Signatur für `tag`; vorher muss sie die Prüfung des Helfers mit `keys` bestehen."""
    version = version_of(tag)
    public = _raw_public(key)
    key_id = trust.key_id(public)
    if trust.find(key_id, keys) is None:
        raise GrantError(f"Der Schlüssel {key_id} steht nicht in deploy/updater/nodvard_deck_updater/trust.py; der "
                         "Update-Helfer würde die Freigabe ablehnen.")
    grant = build_grant(version, digest, key_id, now)
    grant["repo"] = image
    if not grant["issued_at"] < grant["expires_at"] <= grant["issued_at"] + VALID_S:
        raise GrantError("Neue Freigaben dürfen höchstens 90 Tage gelten. Nichts signiert.")
    data = policy.dumps(grant)
    sig = key.sign(data).hex()
    request = {"v": 2, "id": "6f1c2b0e-9a4d-4c1e-8f00-1b2c3d4e5f60", "action": "update", "version": version,
               "created_at": now, "digest": digest, "grant": grant, "sig": sig}
    try:
        policy.parse_request(policy.dumps(request), now=now, keys=keys, repository=image)
    except policy.Refusal as exc:
        raise GrantError(f"Die Prüfung des Helfers lehnt die Freigabe ab ({exc.code}). Nichts geschrieben.") from None
    if not ed25519.verify(public, data, bytes.fromhex(sig)):
        raise GrantError("Gegenprobe der Signatur fehlgeschlagen. Nichts geschrieben.")
    return data, sig


def write_files(out: Path, data: bytes, sig: str, *, image: str = policy.REPOSITORY) -> tuple[Path, Path]:
    out.mkdir(parents=True, exist_ok=True)
    name = PELICAN_GRANT_NAME if image == PELICAN_IMAGE else GRANT_NAME
    grant_path, sig_path = out / name, out / (name + ".sig")
    grant_path.write_bytes(data)
    sig_path.write_text(sig + "\n", encoding="ascii")
    return grant_path, sig_path


def upload(tag: str, files: tuple[Path, Path]) -> None:
    command = ["gh", "release", "upload", tag, *map(str, files), "--clobber", "-R", REPOSITORY]
    command_text = subprocess.list2cmdline(command)
    try:
        done = subprocess.run(command, check=False, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              text=True, encoding="utf-8", errors="replace")
    except FileNotFoundError:
        raise GrantError("„gh“ fehlt. Die beiden Dateien von Hand an den Entwurf hängen.\n"
                         f"Befehl: {command_text}") from None
    if done.returncode != 0:
        raise GrantError(f"Hochladen gescheitert (gh {done.returncode}). Die Dateien liegen in {files[0].parent}.\n"
                         f"Befehl: {command_text}\nAusgabe von gh:\n{done.stdout}")
    if done.stdout:
        print(done.stdout, end="")


def _parse_pelican_grant(data: bytes, signature: bytes, version: str, now: int,
                         keys: tuple[trust.TrustedKey, ...]) -> policy.Request:
    grant = policy.loads_strict(data, max_bytes=policy.REQUEST_MAX_BYTES)
    raw = {"v": 2, "id": "6f1c2b0e-9a4d-4c1e-8f00-1b2c3d4e5f60", "action": "update", "version": version,
           "created_at": now, "digest": grant["digest"], "grant": grant, "sig": signature.decode("ascii").strip()}
    request = policy.parse_request(policy.dumps(raw), now=now, keys=keys, repository=PELICAN_IMAGE)
    policy.check_signature(request, keys=keys)
    return request


def _release_asset(version: str, name: str) -> bytes | None:
    url = f"https://github.com/{REPOSITORY}/releases/download/v{version}/{name}"
    opener = urllib.request.build_opener(_ReleaseRedirect())
    try:
        with opener.open(url, timeout=TIMEOUT_S) as response:
            data = response.read(policy.REQUEST_MAX_BYTES + 1)
    except HTTPError as exc:
        exc.close()
        if exc.code == 404:
            return None
        raise GrantError(f"Öffentliche Pelican-Freigabe für v{version} nicht abrufbar (HTTP {exc.code}).") from None
    except (OSError, ValueError):
        raise GrantError(f"Öffentliche Pelican-Freigabe für v{version} nicht abrufbar.") from None
    return data if len(data) <= policy.REQUEST_MAX_BYTES else None


def _published_pelican_digest(version: str, now: int | None, keys: tuple[trust.TrustedKey, ...]) -> str | None:
    data = _release_asset(version, PELICAN_GRANT_NAME)
    signature = _release_asset(version, PELICAN_GRANT_NAME + ".sig") if data is not None else None
    if data is None or signature is None:
        return None
    try:
        return _parse_pelican_grant(data, signature, version, int(time.time()) if now is None else now, keys).digest
    except (ValueError, KeyError, TypeError, policy.Refusal):
        return None


@contextmanager
def _windows_pelican_lock():
    import ctypes
    from ctypes import wintypes

    class SecurityAttributes(ctypes.Structure):
        _fields_ = [("length", wintypes.DWORD), ("descriptor", ctypes.c_void_p), ("inherit", wintypes.BOOL)]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    convert = ctypes.WinDLL("advapi32", use_last_error=True).ConvertStringSecurityDescriptorToSecurityDescriptorW
    convert.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p), wintypes.LPDWORD)
    convert.restype = wintypes.BOOL
    kernel.CreateMutexExW.argtypes = (
        ctypes.POINTER(SecurityAttributes), wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
    )
    kernel.CreateMutexExW.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    for function in (kernel.ReleaseMutex, kernel.CloseHandle, kernel.LocalFree):
        function.argtypes = (wintypes.HANDLE,)
    kernel.LocalFree.restype = wintypes.HANDLE

    # SYNCHRONIZE und MUTEX_MODIFY_STATE für angemeldete Konten, auch über Sitzungsgrenzen hinweg.
    access = 0x00100001
    descriptor = ctypes.c_void_p()
    if not convert("D:(A;;0x00100001;;;AU)", 1, ctypes.byref(descriptor), None):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        attributes = SecurityAttributes(ctypes.sizeof(SecurityAttributes), descriptor, False)
        handle = kernel.CreateMutexExW(ctypes.byref(attributes), f"Global\\{PELICAN_LOCK_NAME}", 0, access)
        error = ctypes.get_last_error()
    finally:
        kernel.LocalFree(descriptor)
    if not handle:
        raise ctypes.WinError(error)
    try:
        result = kernel.WaitForSingleObject(handle, int(PELICAN_LOCK_TIMEOUT_S * 1000))
        if result == 0x102:  # WAIT_TIMEOUT
            raise GrantError(PELICAN_LOCK_ERROR)
        if result not in (0, 0x80):  # WAIT_OBJECT_0, WAIT_ABANDONED
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            yield
        finally:
            kernel.ReleaseMutex(handle)
    finally:
        kernel.CloseHandle(handle)


@contextmanager
def _unix_pelican_lock():
    import fcntl

    # Ein gemeinsamer Pfad für alle Konten. Die Datei bleibt liegen, damit alle denselben Inode sperren.
    path = f"/tmp/{PELICAN_LOCK_NAME}.lock"
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        with tempfile.NamedTemporaryFile(dir="/tmp", prefix=f".{PELICAN_LOCK_NAME}-") as candidate:
            os.fchmod(candidate.fileno(), 0o644)
            try:
                os.link(candidate.name, path)
            except FileExistsError:
                pass
        fd = os.open(path, flags)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise GrantError(PELICAN_LOCK_ERROR)
        deadline = time.monotonic() + PELICAN_LOCK_TIMEOUT_S
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise GrantError(PELICAN_LOCK_ERROR) from None
                time.sleep(0.1)
        yield
    finally:
        os.close(fd)


def _pelican_promotion_lock():
    return _windows_pelican_lock() if os.name == "nt" else _unix_pelican_lock()


def _pelican_stable_version(body: bytes, digest: str, versions: dict[tuple[int, int, int], str]) -> tuple[int, int, int]:
    index = json.loads(body)
    annotations = index.get("annotations", {}) if isinstance(index, dict) else {}
    annotation = annotations.get("org.opencontainers.image.version") if isinstance(annotations, dict) else None
    if (version := policy.parse_version(annotation)) is not None:
        return version
    # Ältere Indizes haben noch keine Versionsannotation.
    for version, tag in sorted(versions.items(), reverse=True):
        manifest = _registry_manifest(tag, PELICAN_IMAGE, missing_ok=True)
        if manifest is not None and manifest[1] == digest:
            return version
    raise GrantError("Die Version des aktuellen Pelican-stable-Abbilds ließ sich nicht bestimmen.")


def promote_pelican(tag: str, directory: Path, *, now: int | None = None,
                   keys: tuple[trust.TrustedKey, ...] = trust.TRUSTED_KEYS) -> None:
    version = version_of(tag)
    try:
        request = _parse_pelican_grant((directory / PELICAN_GRANT_NAME).read_bytes(),
                                       (directory / (PELICAN_GRANT_NAME + ".sig")).read_bytes(),
                                       version, int(time.time()) if now is None else now, keys)
    except (OSError, ValueError, TypeError, KeyError, policy.Refusal) as exc:
        raise GrantError(f"Keine gültige Pelican-Freigabe: {exc}. stable bleibt unverändert.") from None
    options = {"capture_output": True, "text": True, "encoding": "utf-8", "errors": "replace", "timeout": 60}
    try:
        with _pelican_promotion_lock():
            tags = subprocess.run(["git", "ls-remote", "--tags", "--refs", f"https://github.com/{REPOSITORY}.git", "v*"],
                                  check=False, **options)
            if tags.returncode != 0:
                raise GrantError(f"Release-Tags ließen sich nicht prüfen: {tags.stderr}. stable bleibt unverändert.")
            versions = {parsed: v for v in tag_versions(tags.stdout.splitlines()) if (parsed := policy.parse_version(v))}
            target = policy.parse_version(version)
            if target not in versions:
                raise GrantError(f"Das Release-Tag {tag} fehlt. stable bleibt unverändert.")
            for higher in sorted(versions, reverse=True):
                if higher <= target:
                    break
                higher_tag = versions[higher]
                digest = _published_pelican_digest(higher_tag, now, keys)
                if digest is not None:
                    manifest = _registry_manifest(higher_tag, PELICAN_IMAGE, missing_ok=True)
                    if manifest is not None and manifest[1] == digest:
                        raise GrantError(f"Für v{higher_tag} gibt es bereits ein höheres freigegebenes Pelican-Abbild.")
            if _published_pelican_digest(version, now, keys) != request.digest:
                raise GrantError(f"Für {tag} fehlt eine gültige öffentliche Pelican-Freigabe für diesen Digest.")
            stable = _registry_manifest("stable", PELICAN_IMAGE, missing_ok=True)
            if stable is not None and stable[1] != request.digest and _pelican_stable_version(*stable, versions) > target:
                raise GrantError("Pelican-stable zeigt bereits auf eine höhere Version.")
            command = ["docker", "buildx", "imagetools", "create", "--prefer-index=false", "--tag",
                       f"{PELICAN_IMAGE}:stable", f"{PELICAN_IMAGE}@{request.digest}"]
            done = subprocess.run(command, check=False, **options)
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        raise GrantError(f"Pelican-stable ließ sich nicht setzen: {exc}.") from None
    if done.returncode != 0:
        raise GrantError(f"Pelican-stable ließ sich nicht setzen: {done.stdout}{done.stderr}")
    print(f"Pelican-stable gesetzt: {version}, {request.digest}.")


def make_keys(out: Path, password: bytes) -> list[str]:
    """Legt je einen Schlüssel für `trust.ROLES` verschlüsselt an und gibt die Zeilen für `trust.py` zurück."""
    serialization, crypto_ed25519 = _crypto()
    if len(password) < MIN_PASSWORD:
        raise GrantError(f"Das Passwort braucht mindestens {MIN_PASSWORD} Zeichen.")
    paths = {role: out / f"release-ed25519-{role}.pem" for role in trust.ROLES}
    taken = [str(path) for path in paths.values() if path.exists()]
    if taken:
        raise GrantError(f"Gibt es schon, nichts überschrieben: {', '.join(taken)}")
    out.mkdir(parents=True, exist_ok=True)
    lines = []
    for role, path in paths.items():
        key = crypto_ed25519.Ed25519PrivateKey.generate()
        pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                serialization.BestAvailableEncryption(password))
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(pem)
        public = _raw_public(key)
        lines.append(f'    TrustedKey("{role}", bytes.fromhex("{public.hex()}")),  # {trust.key_id(public)}')
    return lines


def _password(prompt: str, *, twice: bool = False) -> bytes:
    first = getpass.getpass(prompt)
    if twice and getpass.getpass("Noch einmal: ") != first:
        raise GrantError("Die Passwörter sind verschieden.")
    return first.encode("utf-8")


def sync_keys(path: Path, *, keys: tuple[trust.TrustedKey, ...] = trust.TRUSTED_KEYS) -> None:
    lines = ['"""Aus deploy/updater/nodvard_deck_updater/trust.py erzeugt. Dort die Schlüssel pflegen."""',
             "", "TRUSTED_KEYS = ("]
    lines.extend(f'    bytes.fromhex("{key.public.hex()}"),' for key in keys)
    path.write_bytes("\n".join([*lines, ")", ""]).encode("utf-8"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("sync-keys", help="öffentliche Release-Schlüssel aus trust.py ins Backend übernehmen")
    key_cmd = sub.add_parser("key", help="Schlüssel current und next anlegen (einmalig)")
    key_cmd.add_argument("--out", type=Path, required=True)
    sign_cmd = sub.add_parser("sign", help="eine Version freigeben")
    sign_cmd.add_argument("tag")
    sign_cmd.add_argument("--key", type=Path, required=True)
    sign_cmd.add_argument("--out", type=Path, default=Path.cwd())
    sign_cmd.add_argument("--expect-digest", metavar="sha256:…", help="Digest aus dem Lauf von release.yml (Job image)")
    sign_cmd.add_argument("--trust-registry", action="store_true",
                          help="ohne Vergleich signieren, was ghcr.io gerade liefert")
    sign_cmd.add_argument("--upload", action="store_true", help="beide Dateien mit gh an den Entwurf hängen")
    sign_cmd.add_argument("--pelican", action="store_true", help="das Pelican-Abbild mit eigenem Digest freigeben")
    sign_cmd.add_argument("--verify-attestation", action="store_true",
                          help="Herkunft mit gh prüfen; fehlt der Befehl, wird nichts signiert")
    promote_cmd = sub.add_parser("promote-pelican", help="stable auf den freigegebenen Pelican-Digest setzen")
    promote_cmd.add_argument("tag")
    promote_cmd.add_argument("--grant-dir", type=Path, default=Path.cwd(), help="Ordner der Pelican-Freigabe")
    args = parser.parse_args(argv)
    try:
        if args.command == "sync-keys":
            path = REPO_ROOT / "backend/src/nodvard_deck/core/release_keys.py"
            sync_keys(path)
            print(f"Öffentliche Release-Schlüssel übernommen: {path}")
            return 0
        if args.command == "key":
            lines = make_keys(args.out, _password("Passwort für die Schlüssel: ", twice=True))
            print("Schlüssel angelegt. In trust.py bei TRUSTED_KEYS eintragen (nur diese öffentlichen Zeilen):")
            print("\n".join(lines))
            print("Danach python scripts/release_grant.py sync-keys ausführen.")
            print("Die Datei mit „next“ getrennt aufbewahren, nie in Nextcloud oder im Repository.")
            return 0
        if args.command == "promote-pelican":
            promote_pelican(args.tag, args.grant_dir)
            return 0
        version = version_of(args.tag)
        image = PELICAN_IMAGE if args.pelican else policy.REPOSITORY
        expected = expected_digest(args.expect_digest, args.trust_registry)
        digest = checked_digest(version, expected, image=image)
        if args.verify_attestation:
            verify_attestation(version, digest, image=image)
        if expected is None:
            print(f"Ohne Vergleich: ghcr.io liefert für {version} {digest}. Nur weitermachen, wenn das der Digest aus "
                  "dem Lauf von release.yml ist.", file=sys.stderr)
        key = load_private_key(args.key, _password(f"Passwort für {args.key.name}: "))
        data, sig = sign(args.tag, key, digest=digest, now=int(time.time()), image=image)
        files = write_files(args.out, data, sig, image=image)
        print(f"Freigabe für {version}: {digest}, Schlüssel {json.loads(data)['key_id']}, 90 Tage gültig.")
        print(f"Geschrieben: {files[0]} und {files[1]}")
        if args.upload:
            upload(args.tag, files)
            print(f"An den Entwurf {args.tag} gehängt.")
        return 0
    except GrantError as exc:
        print(f"Fehler: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
