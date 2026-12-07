"""scripts/release_grant.py: Schlüssel anlegen und eine Version für den Update-Helfer freigeben."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import stat
import sys
from email.message import Message
from io import BytesIO
from pathlib import Path
from urllib.response import addinfourl

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519 as crypto_ed25519
from nodvard_deck.core import updates

REPO_ROOT = Path(__file__).resolve().parents[2]
NOW = 1793200000
DIGEST = "sha256:" + "4f" * 32
PASSWORD = b"richtig-langes-passwort"
INDEX = b'{"schemaVersion":2,"mediaType":"application/vnd.oci.image.index.v1+json"}'
INDEX_DIGEST = "sha256:" + hashlib.sha256(INDEX).hexdigest()


@pytest.fixture
def tool(monkeypatch):
    monkeypatch.setattr(sys, "path", list(sys.path))
    for name in [n for n in sys.modules if n == "nodvard_deck_updater" or n.startswith("nodvard_deck_updater.")]:
        monkeypatch.delitem(sys.modules, name)
    spec = importlib.util.spec_from_file_location("nodvard_release_grant", REPO_ROOT / "scripts" / "release_grant.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    yield module
    for name in [n for n in sys.modules if n == "nodvard_deck_updater" or n.startswith("nodvard_deck_updater.")]:
        del sys.modules[name]


@pytest.fixture
def key():
    return crypto_ed25519.Ed25519PrivateKey.generate()


def _trusted(tool, key):
    public = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return (tool.trust.TrustedKey("current", public),)


def test_a_signed_grant_passes_the_helper_and_the_dashboard(tool, key, tmp_path):
    data, sig = tool.sign("v0.12.0", key, digest=DIGEST, now=NOW, keys=_trusted(tool, key))
    grant = json.loads(data)
    assert data == tool.policy.dumps(grant), "genau die Bytes, die der Helfer nachrechnet"
    assert grant == {"fmt": 1, "repo": "ghcr.io/nodvard/deck", "version": "0.12.0", "digest": DIGEST,
                     "key_id": _trusted(tool, key)[0].key_id, "issued_at": NOW, "expires_at": NOW + 90 * 86400}
    grant_path, sig_path = tool.write_files(tmp_path, data, sig)
    found = updates.parse_grant(grant_path.read_bytes(), sig_path.read_bytes(), version="0.12.0", digest=DIGEST)
    assert found == {"grant": grant, "sig": sig}
    raw = {"v": 2, "id": "0f1c2b0e-9a4d-4c1e-8f00-1b2c3d4e5f60", "action": "update", "version": "0.12.0",
           "created_at": NOW + 3600, "digest": DIGEST, "grant": found["grant"], "sig": found["sig"]}
    request = tool.policy.parse_request(tool.policy.dumps(raw), now=NOW + 3600, keys=_trusted(tool, key))
    assert request.grant.digest == DIGEST


@pytest.mark.parametrize("duration", [0, 90 * 86400 + 1, 365 * 86400])
def test_new_grants_outside_the_time_limit_are_not_signed(tool, key, monkeypatch, duration):
    grant = tool.build_grant("0.15.1", DIGEST, _trusted(tool, key)[0].key_id, NOW)
    grant["expires_at"] = NOW + duration
    monkeypatch.setattr(tool, "build_grant", lambda *args: grant)

    class NoSign:
        def public_key(self):
            return key.public_key()

        def sign(self, data):
            pytest.fail("keine Signatur außerhalb der erlaubten Laufzeit")

    with pytest.raises(tool.GrantError, match="höchstens 90 Tage"):
        tool.sign("v0.15.1", NoSign(), digest=DIGEST, now=NOW, keys=_trusted(tool, key))


@pytest.mark.parametrize("age", [100 * 86400, 365 * 86400 - 1, 365 * 86400])
def test_old_year_long_grants_remain_valid_until_expiry(tool, key, age):
    issued_at = NOW - age
    grant = {"fmt": 1, "repo": "ghcr.io/nodvard/deck", "version": "0.15.1", "digest": DIGEST,
             "key_id": _trusted(tool, key)[0].key_id, "issued_at": issued_at,
             "expires_at": issued_at + 365 * 86400}
    data = tool.policy.dumps(grant)
    sig = key.sign(data).hex()
    assert updates.parse_grant(data, sig.encode(), version="0.15.1", digest=DIGEST) == {"grant": grant, "sig": sig}
    raw = {"v": 2, "id": "0f1c2b0e-9a4d-4c1e-8f00-1b2c3d4e5f60", "action": "update", "version": "0.15.1",
           "created_at": NOW, "digest": DIGEST, "grant": grant, "sig": sig}
    if age < 365 * 86400:
        request = tool.policy.parse_request(tool.policy.dumps(raw), now=NOW, keys=_trusted(tool, key))
        assert request.grant.expires_at == issued_at + 365 * 86400
    else:
        with pytest.raises(tool.policy.Refusal, match="grant_expired"):
            tool.policy.parse_request(tool.policy.dumps(raw), now=NOW, keys=_trusted(tool, key))


def test_a_key_that_is_not_in_trust_signs_nothing(tool, key):
    with pytest.raises(tool.GrantError, match="steht nicht in deploy/updater"):
        tool.sign("v0.12.0", key, digest=DIGEST, now=NOW)
    other = crypto_ed25519.Ed25519PrivateKey.generate()
    with pytest.raises(tool.GrantError, match="steht nicht"):
        tool.sign("v0.12.0", key, digest=DIGEST, now=NOW, keys=_trusted(tool, other))


@pytest.mark.parametrize("tag", ["0.12.0", "v0.12.0-rc1", "v0.12", "v0.12.0\n", "v1.0.0+build"])
def test_only_tags_of_final_versions_get_a_grant(tool, key, tag):
    with pytest.raises(tool.GrantError, match="kein Tag einer fertigen Version"):
        tool.sign(tag, key, digest=DIGEST, now=NOW, keys=_trusted(tool, key))


def test_the_helper_check_stops_a_bad_digest(tool, key):
    with pytest.raises(tool.GrantError, match="bad_request"):
        tool.sign("v0.12.0", key, digest="sha256:kaputt", now=NOW, keys=_trusted(tool, key))


def _fake_registry(monkeypatch, tool, manifest: bytes, header: str | None):
    asked = []

    def respond(handler, request):
        asked.append((request.full_url, dict(request.header_items())))
        headers = Message()
        if request.full_url.startswith("https://ghcr.io/token?"):
            body = b'{"token": "anon"}'
        else:
            body = manifest
            if header is not None:
                headers["Docker-Content-Digest"] = header
        response = addinfourl(BytesIO(body), headers, request.full_url, 200)
        response.msg = "OK"
        return response

    monkeypatch.setattr(tool.urllib.request, "getproxies", lambda: {})
    monkeypatch.setattr(tool.urllib.request.HTTPSHandler, "https_open", respond)
    return asked


def test_the_digest_comes_from_ghcr_like_in_the_update_check(tool, monkeypatch):
    manifest = b'{"schemaVersion":2}'
    digest = "sha256:" + hashlib.sha256(manifest).hexdigest()
    asked = _fake_registry(monkeypatch, tool, manifest, digest)
    assert tool.registry_digest("0.12.0") == digest
    assert [url for url, _ in asked] == [
        "https://ghcr.io/token?scope=repository%3Anodvard%2Fdeck%3Apull&service=ghcr.io",
        "https://ghcr.io/v2/nodvard/deck/manifests/0.12.0",
    ]
    assert asked[1][1]["Authorization"] == "Bearer anon" and "image.index" in asked[1][1]["Accept"]


def test_a_digest_header_that_does_not_match_the_manifest_stops(tool, monkeypatch):
    _fake_registry(monkeypatch, tool, b'{"schemaVersion":2}', "sha256:" + "5e" * 32)
    with pytest.raises(tool.GrantError, match="nennt sha256:5e"):
        tool.registry_digest("0.12.0")


def test_keys_are_made_once_encrypted_and_only_for_the_owner(tool, tmp_path):
    lines = tool.make_keys(tmp_path, PASSWORD)
    files = sorted(tmp_path.iterdir())
    assert [f.name for f in files] == ["release-ed25519-current.pem", "release-ed25519-next.pem"]
    for path in files:
        if sys.platform != "win32":  # Windows kennt keine Unix-Rechte.
            assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert b"ENCRYPTED" in path.read_bytes()
        with pytest.raises(tool.GrantError, match="falsches Passwort"):
            tool.load_private_key(path, b"falsch-falsch-falsch")
    keys = [tool.load_private_key(path, PASSWORD) for path in files]
    publics = {tool._raw_public(k).hex() for k in keys}
    assert len(lines) == 2 and all(any(p in line for p in publics) for line in lines)
    assert lines[0].startswith('    TrustedKey("current", bytes.fromhex("')
    with pytest.raises(tool.GrantError, match="nichts überschrieben"):
        tool.make_keys(tmp_path, PASSWORD)
    with pytest.raises(tool.GrantError, match="mindestens 12"):
        tool.make_keys(tmp_path / "neu", b"kurz")


def test_upload_hangs_both_files_on_the_draft(tool, monkeypatch, tmp_path, capsys):
    calls = []

    class Done:
        returncode = 0
        stdout = "Freigabe hochgeladen\n"

    monkeypatch.setattr(tool.subprocess, "run", lambda command, **kwargs: calls.append(command) or Done())
    files = (tmp_path / tool.GRANT_NAME, tmp_path / tool.SIG_NAME)
    tool.upload("v0.12.0", files)
    assert calls == [["gh", "release", "upload", "v0.12.0", str(files[0]), str(files[1]), "--clobber",
                      "-R", "nodvard/deck"]]
    assert capsys.readouterr().out == "Freigabe hochgeladen\n"


def test_upload_failure_shows_the_command_and_gh_output(tool, monkeypatch, tmp_path, capsys):
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        return tool.subprocess.CompletedProcess(command, 1, stdout="Upload wird versucht\nrelease not found\n")

    monkeypatch.setattr(tool.subprocess, "run", run)
    code, _, _, out = _sign_cli(tool, monkeypatch, tmp_path, "--expect-digest", INDEX_DIGEST, "--upload")
    err = capsys.readouterr().err
    assert code == 1
    command, kwargs = calls[0]
    assert tool.subprocess.list2cmdline(command) in err
    assert "Upload wird versucht\nrelease not found" in err
    assert "Hochladen gescheitert (gh 1)" in err and str(out) in err
    assert kwargs["stdout"] == tool.subprocess.PIPE and kwargs["stderr"] == tool.subprocess.STDOUT


def test_missing_gh_shows_the_command(tool, monkeypatch, tmp_path):
    calls = []

    def missing(command, **kwargs):
        calls.append(command)
        raise FileNotFoundError("gh")

    monkeypatch.setattr(tool.subprocess, "run", missing)
    files = (tmp_path / tool.GRANT_NAME, tmp_path / tool.SIG_NAME)
    with pytest.raises(tool.GrantError) as caught:
        tool.upload("v0.12.0", files)
    assert "„gh“ fehlt" in str(caught.value)
    assert tool.subprocess.list2cmdline(calls[0]) in str(caught.value)


def test_trust_never_holds_a_private_key():
    source = (REPO_ROOT / "deploy" / "updater" / "nodvard_deck_updater" / "trust.py").read_text(encoding="utf-8")
    assert "TRUSTED_KEYS" in source and "-----BEGIN" not in source, "nie ein privater Schlüssel im Repository"


@pytest.mark.parametrize(("value", "trust", "message"), [
    (None, False, "--expect-digest sha256:… angeben"),
    (DIGEST, True, "schließen sich aus"),
    ("sha256:" + "4F" * 32, False, "kein Digest"),
    ("sha256:" + "4f" * 31, False, "kein Digest"),
    ("ghcr.io/nodvard/deck:0.12.0@" + DIGEST, False, "kein Digest"),
    (DIGEST + "\n", False, "kein Digest"),
])
def test_the_expected_digest_is_required_and_strict(tool, value, trust, message):
    with pytest.raises(tool.GrantError, match=message):
        tool.expected_digest(value, trust)


def _sign_cli(tool, monkeypatch, tmp_path, *extra):
    asked = _fake_registry(monkeypatch, tool, INDEX, INDEX_DIGEST)
    tool.make_keys(tmp_path / "keys", PASSWORD)
    pem = tmp_path / "keys" / "release-ed25519-current.pem"
    trusted = _trusted(tool, tool.load_private_key(pem, PASSWORD))
    real_sign = tool.sign
    monkeypatch.setattr(tool, "sign", lambda tag, key, **kw: real_sign(tag, key, keys=trusted, **kw))
    prompts = []
    monkeypatch.setattr(tool, "_password", lambda prompt, **kw: prompts.append(prompt) or PASSWORD)
    out = tmp_path / "out"
    code = tool.main(["sign", "v0.12.0", "--key", str(pem), "--out", str(out), *extra])
    return code, asked, prompts, out


def test_the_grant_is_signed_when_ghcr_matches_the_expected_digest(tool, monkeypatch, tmp_path, capsys):
    code, asked, prompts, out = _sign_cli(tool, monkeypatch, tmp_path, "--expect-digest", INDEX_DIGEST)
    assert code == 0, capsys.readouterr().err
    grant = json.loads((out / tool.GRANT_NAME).read_bytes())
    assert grant["digest"] == INDEX_DIGEST
    assert grant["expires_at"] - grant["issued_at"] == 90 * 86400
    assert "90 Tage gültig." in capsys.readouterr().out
    assert len(asked) == 2 and len(prompts) == 1


def test_a_different_digest_on_ghcr_signs_nothing(tool, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(tool.subprocess, "run", lambda *a, **kw: pytest.fail("nichts hochladen"))
    code, asked, prompts, out = _sign_cli(tool, monkeypatch, tmp_path, "--expect-digest", DIGEST, "--upload")
    err = capsys.readouterr().err
    assert code == 1 and len(asked) == 2
    assert f"liefert für 0.12.0 {INDEX_DIGEST}" in err and f"erwartet war {DIGEST}" in err
    assert not out.exists(), "keine Freigabe geschrieben"
    assert prompts == [], "nach dem Passwort wird gar nicht erst gefragt"


@pytest.mark.parametrize(("extra", "message"), [
    ((), "--expect-digest sha256:… angeben"),
    (("--expect-digest", "sha256:ABC"), "kein Digest"),
    (("--expect-digest", INDEX_DIGEST, "--trust-registry"), "schließen sich aus"),
])
def test_without_a_valid_expected_digest_nothing_is_asked(tool, monkeypatch, tmp_path, capsys, extra, message):
    code, asked, prompts, out = _sign_cli(tool, monkeypatch, tmp_path, *extra)
    assert code == 1 and message in capsys.readouterr().err
    assert asked == [] and prompts == [] and not out.exists()


def test_no_answer_from_ghcr_signs_nothing(tool, monkeypatch, tmp_path, capsys):
    def unreachable(handler, request):
        raise OSError("Netz weg")

    tool.make_keys(tmp_path / "keys", PASSWORD)
    monkeypatch.setattr(tool.urllib.request, "getproxies", lambda: {})
    monkeypatch.setattr(tool.urllib.request.HTTPSHandler, "https_open", unreachable)
    monkeypatch.setattr(tool, "_password", lambda prompt, **kw: pytest.fail("kein Passwort ohne Digest"))
    code = tool.main(["sign", "v0.12.0", "--key", str(tmp_path / "keys" / "release-ed25519-current.pem"),
                      "--out", str(tmp_path / "out"), "--expect-digest", INDEX_DIGEST])
    assert code == 1 and "antwortet nicht" in capsys.readouterr().err
    assert not (tmp_path / "out").exists()


def test_trust_registry_signs_what_ghcr_delivers_with_a_warning(tool, monkeypatch, tmp_path, capsys):
    code, _, _, out = _sign_cli(tool, monkeypatch, tmp_path, "--trust-registry")
    assert code == 0
    assert f"Ohne Vergleich: ghcr.io liefert für 0.12.0 {INDEX_DIGEST}" in capsys.readouterr().err
    assert json.loads((out / tool.GRANT_NAME).read_bytes())["digest"] == INDEX_DIGEST


def test_attestation_check_is_optional(tool, monkeypatch, tmp_path):
    monkeypatch.setattr(tool.subprocess, "run", lambda *a, **kw: pytest.fail("keine Herkunftsprüfung ohne Schalter"))
    code, _, prompts, out = _sign_cli(tool, monkeypatch, tmp_path, "--expect-digest", INDEX_DIGEST)
    assert code == 0 and len(prompts) == 1
    assert json.loads((out / tool.GRANT_NAME).read_bytes())["digest"] == INDEX_DIGEST


def test_attestation_check_uses_the_digest_workflow_and_tag(tool, monkeypatch, tmp_path, capsys):
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        assert kwargs["timeout"] == 60 and kwargs["capture_output"] is True
        return tool.subprocess.CompletedProcess(command, 0, stdout="verified\n", stderr="")

    monkeypatch.setattr(tool.subprocess, "run", run)
    code, _, prompts, out = _sign_cli(tool, monkeypatch, tmp_path, "--expect-digest", INDEX_DIGEST, "--verify-attestation")
    assert code == 0 and len(prompts) == 1
    assert calls == [
        ["gh", "attestation", "verify", "--help"],
        ["gh", "attestation", "verify", f"oci://ghcr.io/nodvard/deck@{INDEX_DIGEST}", "--repo", "nodvard/deck",
         "--signer-workflow", "nodvard/deck/.github/workflows/release.yml", "--source-ref", "refs/tags/v0.12.0",
         "--deny-self-hosted-runners"],
    ]
    assert "Herkunft geprüft:" in capsys.readouterr().out
    assert json.loads((out / tool.GRANT_NAME).read_bytes())["digest"] == INDEX_DIGEST


@pytest.mark.parametrize("missing", [True, False], ids=["gh-fehlt", "alter-gh-befehl"])
def test_missing_attestation_command_signs_nothing_and_asks_no_password(tool, monkeypatch, tmp_path, capsys, missing):
    def run(command, **kwargs):
        assert command == ["gh", "attestation", "verify", "--help"]
        if missing:
            raise FileNotFoundError("gh")
        return tool.subprocess.CompletedProcess(command, 1, stdout="", stderr="unknown command")

    monkeypatch.setattr(tool.subprocess, "run", run)
    code, _, prompts, out = _sign_cli(tool, monkeypatch, tmp_path, "--expect-digest", INDEX_DIGEST, "--verify-attestation")
    assert code == 1 and prompts == [] and not out.exists()
    assert "Nichts signiert" in capsys.readouterr().err


@pytest.mark.parametrize("failure", ["rejected", "timeout", "oserror"])
def test_failed_attestation_check_signs_nothing_and_asks_no_password(tool, monkeypatch, tmp_path, capsys, failure):
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        if command[-1] == "--help":
            return tool.subprocess.CompletedProcess(command, 0, stdout="", stderr="")
        if failure == "timeout":
            raise tool.subprocess.TimeoutExpired(command, 60)
        if failure == "oserror":
            raise OSError("Zugriff verweigert")
        return tool.subprocess.CompletedProcess(command, 1, stdout="prüfen\n", stderr="wrong identity")

    monkeypatch.setattr(tool.subprocess, "run", run)
    code, _, prompts, out = _sign_cli(tool, monkeypatch, tmp_path, "--expect-digest", INDEX_DIGEST,
                                    "--verify-attestation", "--upload")
    assert code == 1 and prompts == [] and not out.exists()
    assert len(calls) == 2 and all(c[:3] == ["gh", "attestation", "verify"] for c in calls)
    err = capsys.readouterr().err
    assert "Nichts signiert" in err
    if failure == "rejected":
        assert "wrong identity" in err


def test_digest_mismatch_stops_before_attestation_check(tool, monkeypatch, tmp_path):
    monkeypatch.setattr(tool.subprocess, "run", lambda *a, **kw: pytest.fail("erst Digest vergleichen"))
    code, _, prompts, out = _sign_cli(tool, monkeypatch, tmp_path, "--expect-digest", DIGEST, "--verify-attestation")
    assert code == 1 and prompts == [] and not out.exists()
