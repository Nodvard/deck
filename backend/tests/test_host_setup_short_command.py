"""Kurzer Einrichtungsbefehl: eine Zeile, die das Skript von Deck lädt und erst nach geprüfter Summe ausführt."""

from __future__ import annotations

import hashlib
import logging
import os
import re
import subprocess

import pytest
from test_core_ssh_stdin import login_shell
from test_host_access_api import (  # noqa: F401  (_cleanup_runtime: autouse-Fixture)
    _auth,
    _bootstrap_owner,
    _cleanup_runtime,
    _docker_host_with_key,
    _make_host,
    _setup_url,
)
from test_host_setup_command import _shield
from test_host_setup_helpers import USER, _helper_sandbox
from test_host_setup_script import KEY, NO_PROCESSES, _stub, needs_sh

from nodvard_deck.core import log_filters
from nodvard_deck.models import HostCredential
from nodvard_deck.services import host_setup, setup_links
from nodvard_deck.services.host_setup import build_setup_script

BASE = "http://192.0.2.20:8080"
URL_RE = re.compile(r"'(https?://[^']+/api/v1/einrichtung/([A-Za-z0-9_-]{43}))'")
SHA_RE = re.compile(r"echo '([0-9a-f]{64})  '")


@pytest.fixture(autouse=True)
def _fresh_links():
    setup_links.reset_registry()
    yield
    setup_links.reset_registry()


def _parts(command: str) -> tuple[str, str, str]:
    """Adresse, Token und Prüfsumme aus dem kurzen Befehl."""
    url, token = URL_RE.search(command).groups()
    return url, token, SHA_RE.search(command).group(1)


async def _shown(client, token, base: str | None = BASE, **params) -> tuple[dict, dict, dict]:
    host, gen = await _docker_host_with_key(client, token)
    query = {"sudo": "true", **({"base": base} if base is not None else {}), **params}
    r = await client.get(_setup_url(host["id"], gen["credential"]["id"]), params=query, headers=_auth(token))
    assert r.status_code == 200, r.text
    return host, gen, r.json()


# ---------------------------------------------------------------------------
# Befehl
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("base", [BASE, "https://nodvard-deck.heimnetz.example.org", "http://[fd00::1234:5678]:8080"])
def test_short_command_is_one_line_under_300_characters_even_with_shield(base):
    _, long_command = build_setup_script("deck", KEY, sudo=True, helpers=[_shield()], full_sudo=True)
    body = (long_command + "\n").encode()
    assert len(body) > 4095, "der lange Befehl bringt Shield mit"
    url = f"{base}{setup_links.ROUTE}{'A' * 43}"
    for command in host_setup.short_setup_commands(url, hashlib.sha256(body).hexdigest()):
        print(f"{len(command)} Zeichen: {command}")
        assert "\n" not in command and len(command) < 300
        assert command.startswith("F=$(mktemp) && ") and command.endswith('; rm -f "$F"')
    curl, wget = host_setup.short_setup_commands(url, "0" * 64)
    assert f"curl -fsS -o \"$F\" '{url}'" in curl and f"wget -qO \"$F\" '{url}'" in wget


@pytest.mark.parametrize("url", [
    "http://deck/api/v1/einrichtung/x'; id; '", "ftp://deck/api/v1/einrichtung/x", "http://deck/a b", "http://de$ck/x",
])
def test_short_command_refuses_addresses_that_would_break_the_quotes(url):
    with pytest.raises(host_setup.SetupError):
        host_setup.short_setup_commands(url, "0" * 64)
    with pytest.raises(host_setup.SetupError):
        host_setup.short_setup_commands(f"{BASE}/api/v1/einrichtung/x", "'; id; '")


@pytest.mark.parametrize(("raw", "expected"), [
    ("http://192.168.1.10:8080", "http://192.168.1.10:8080"),
    ("HTTPS://Deck.Example.org/", "https://deck.example.org"),
    ("http://[fd00::1]:8081", "http://[fd00::1]:8081"),
    ("http://deck.local:8080/pfad", None),
    ("http://user:" + "pw@deck:8080", None),
    ("http://deck:99999", None),
    ("http://deck:8080?x=1", None),
    ("javascript:alert(1)", None),
    ("http://deck'x", None),
    ("http://[nicht-ipv6]:80", None),
    ("http://a..b", None),
    ("", None),
    (None, None),
])
def test_base_address_takes_only_scheme_host_and_port(raw, expected):
    assert setup_links.normalize_base(raw) == expected


def test_configured_address_wins_and_localhost_gives_the_long_command():
    assert setup_links.choose_base("http://10.0.0.2:8080", BASE) == ("http://10.0.0.2:8080", None)
    assert setup_links.choose_base(None, BASE) == (BASE, None)
    assert setup_links.choose_base("  ", BASE) == (BASE, None)
    for local in ("http://localhost:8080", "http://127.0.0.1:8080", "http://[::1]:8080", "http://deck.localhost"):
        assert setup_links.choose_base(None, local) == (None, setup_links.LOCAL_BASE)
        assert setup_links.choose_base(local, BASE) == (None, setup_links.LOOPBACK_PUBLIC_URL)
    assert setup_links.choose_base(None, None) == (None, setup_links.NO_BASE)
    assert setup_links.choose_base("deck:8080/pfad", BASE) == (None, setup_links.BAD_PUBLIC_URL)


# ---------------------------------------------------------------------------
# GET /hosts/{id}/credentials/{cid}/setup und GET /einrichtung/{token}
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_shown_command_loads_exactly_the_long_command_and_its_checksum_matches(client):
    token = await _bootstrap_owner(client)
    _, _, body = await _shown(client, token)
    command = body["short_command"]
    assert len(command) < 300 and "\n" not in command
    assert body["short_command_note"] is None and body["short_command_expires_in_s"] == 30 * 60
    url, link_token, sha = _parts(command)
    assert url.startswith(f"{BASE}/api/v1/einrichtung/")
    wget = body["short_command_wget"]
    assert "wget -qO" in wget and _parts(wget) == (url, link_token, sha)

    script = await client.get(f"/api/v1/einrichtung/{link_token}")
    assert script.status_code == 200
    assert script.headers["content-type"] == "text/plain; charset=utf-8"
    assert script.headers["cache-control"] == "no-store"
    assert script.content == (body["one_liner"] + "\n").encode()
    assert hashlib.sha256(script.content).hexdigest() == sha
    # Mehrmals abrufbar, solange es gilt: etwa nach einem Abbruch noch einmal einfügen.
    assert (await client.get(f"/api/v1/einrichtung/{link_token}")).content == script.content


@pytest.mark.asyncio
async def test_every_invalid_token_gets_the_same_404(client, monkeypatch):
    token = await _bootstrap_owner(client)
    _, _, body = await _shown(client, token)
    _, link_token, _ = _parts(body["short_command"])
    unknown = await client.get(f"/api/v1/einrichtung/{'B' * 43}")
    assert unknown.status_code == 404
    for path in (f"/api/v1/einrichtung/{link_token[:-1]}", f"/api/v1/einrichtung/{link_token}x", "/api/v1/einrichtung/%27"):
        wrong = await client.get(path)
        assert (wrong.status_code, wrong.json()) == (404, unknown.json())
    assert (await client.get("/api/v1/einrichtung/")).status_code == 404, "ohne Token"
    assert (await client.post(f"/api/v1/einrichtung/{link_token}")).status_code == 405, "nur GET"

    now = setup_links.time.monotonic()
    monkeypatch.setattr(setup_links.time, "monotonic", lambda: now + 30 * 60 + 1)
    expired = await client.get(f"/api/v1/einrichtung/{link_token}")
    assert (expired.status_code, expired.json()) == (404, unknown.json()), "abgelaufen wie unbekannt"
    assert len(setup_links.get_registry()) == 0, "abgelaufene Skripte fallen aus dem Speicher"


@pytest.mark.asyncio
async def test_token_is_bound_to_server_credential_and_key(client, db_session):
    token = await _bootstrap_owner(client)
    host, gen, body = await _shown(client, token)
    other = await _make_host(client, token, "anderer")
    _, link_token, _ = _parts(body["short_command"])
    url = f"/api/v1/einrichtung/{link_token}"
    credential = await db_session.get(HostCredential, gen["credential"]["id"])

    # Ein anderer Server: der Zugang hängt nicht mehr an dem Server, für den der Befehl angezeigt wurde.
    credential.host_id = other["id"]
    await db_session.commit()
    assert (await client.get(url)).status_code == 404
    credential.host_id = host["id"]
    await db_session.commit()
    assert (await client.get(url)).status_code == 200

    # Ein neuer Schlüssel für denselben Zugang.
    second = await client.post(f"/api/v1/hosts/{host['id']}/credentials/generate-key", json={}, headers=_auth(token))
    assert second.status_code == 201, second.text
    original = credential.secret_id
    credential.secret_id = (await db_session.get(HostCredential, second.json()["credential"]["id"])).secret_id
    await db_session.commit()
    assert (await client.get(url)).status_code == 404
    credential.secret_id = original
    await db_session.commit()
    assert (await client.get(url)).status_code == 200

    # Zugang gelöscht.
    await db_session.delete(credential)
    await db_session.commit()
    assert (await client.get(url)).status_code == 404


@pytest.mark.asyncio
async def test_token_ends_with_the_login_that_showed_the_command(client):
    await _bootstrap_owner(client)
    login = await client.post("/api/v1/auth/login", json={"username": "owner1", "password": "correct-horse-battery"})
    _, _, body = await _shown(client, login.json()["access_token"])
    _, link_token, _ = _parts(body["short_command"])
    assert (await client.get(f"/api/v1/einrichtung/{link_token}")).status_code == 200
    left = await client.post("/api/v1/auth/logout", json={"refresh_key": login.json()["refresh_key"]})
    assert left.status_code == 204
    assert (await client.get(f"/api/v1/einrichtung/{link_token}")).status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize(("base", "public_url", "note"), [
    (None, None, setup_links.NO_BASE),
    ("http://localhost:8080", None, setup_links.LOCAL_BASE),
    ("http://127.0.0.1:8080", None, setup_links.LOCAL_BASE),
    (BASE, "http://localhost:8080", setup_links.LOOPBACK_PUBLIC_URL),
    (BASE, "kein-url", setup_links.BAD_PUBLIC_URL),
])
async def test_without_a_reachable_address_only_the_long_command_is_shown(client, test_settings, base, public_url, note):
    test_settings.public_url = public_url
    token = await _bootstrap_owner(client)
    _, _, body = await _shown(client, token, base=base)
    assert body["short_command"] is None and body["short_command_wget"] is None
    assert body["short_command_expires_in_s"] is None
    assert body["short_command_note"] == note
    assert body["one_liner"].startswith('S=; [ "$(id -u)" = 0 ] || S=sudo; $S sh -c ')
    assert len(setup_links.get_registry()) == 0, "ohne kurzen Befehl legt Deck kein Skript ab"


@pytest.mark.asyncio
async def test_configured_public_url_goes_into_the_command(client, test_settings):
    test_settings.public_url = "https://deck.example.org/"
    token = await _bootstrap_owner(client)
    _, _, body = await _shown(client, token, base="http://localhost:8080")
    assert _parts(body["short_command"])[0].startswith("https://deck.example.org/api/v1/einrichtung/")


@pytest.mark.asyncio
async def test_setup_still_needs_write_permission(client):
    token = await _bootstrap_owner(client)
    host, gen = await _docker_host_with_key(client, token)
    r = await client.get(_setup_url(host["id"], gen["credential"]["id"]), params={"base": BASE})
    assert r.status_code == 401
    assert len(setup_links.get_registry()) == 0


@pytest.mark.asyncio
async def test_token_never_reaches_the_logs(client, caplog):
    caplog.set_level(logging.DEBUG)
    token = await _bootstrap_owner(client)
    _, _, body = await _shown(client, token)
    _, link_token, _ = _parts(body["short_command"])
    assert (await client.get(f"/api/v1/einrichtung/{link_token}")).status_code == 200
    # Ohne die Zeilen des Test-Clients (httpx): Die stehen nur im Test, nicht auf dem Deck-Server.
    assert link_token not in "\n".join(r.getMessage() for r in caplog.records if r.name != "httpx")
    fetched = [r.getMessage() for r in caplog.records if "host_setup_script_fetched" in r.getMessage()]
    assert len(fetched) == 1 and link_token not in fetched[0], "der Abruf steht im Log, das Token nicht"
    record = logging.LogRecord(
        "uvicorn.access", logging.INFO, __file__, 1, '%s - "%s %s HTTP/%s" %d',
        ("10.0.0.5:51234", "GET", f"/api/v1/einrichtung/{link_token}", "1.1", 200), None,
    )
    log_filters.TicketRedactFilter().filter(record)
    assert record.getMessage() == '10.0.0.5:51234 - "GET /api/v1/einrichtung/… HTTP/1.1" 200'
    for path in (f"/api/v1/einrichtung/{link_token}?x=1", f"/proxy/api/v1/einrichtung/{link_token}/x/einrichtung/y"):
        assert link_token not in log_filters.redact_path(path)


def test_registry_keeps_only_the_token_hash_and_limits_memory(monkeypatch):
    registry = setup_links.SetupLinkRegistry()
    kwargs = {"host_id": "h", "secret_id": "s", "user_id": "u", "login_id": None, "stamp": "", "body": b"echo\n"}
    token, link = registry.create(credential_id="c", **kwargs)
    assert len(token) == 43 and link.digest == hashlib.sha256(token.encode()).digest()
    assert token.encode() not in repr(link).encode()
    assert registry.get(token) is link
    for _ in range(setup_links.MAX_LINKS_PER_CREDENTIAL):
        registry.create(credential_id="c", **kwargs)
    assert registry.get(token) is None, "der älteste Befehl desselben Zugangs fällt heraus"
    assert len(registry) == setup_links.MAX_LINKS_PER_CREDENTIAL
    for i in range(setup_links.MAX_LINKS + 5):
        registry.create(credential_id=f"c{i}", **kwargs)
    assert len(registry) == setup_links.MAX_LINKS


# ---------------------------------------------------------------------------
# Der Befehl in einer echten Shell
# ---------------------------------------------------------------------------


@needs_sh
@pytest.mark.parametrize("shell", ["bash", "dash"])
@pytest.mark.parametrize("tool", ["curl", "wget"])
@pytest.mark.parametrize("delivered", ["echt", "verändert"])
def test_short_command_runs_the_script_only_with_the_right_checksum(tmp_path, monkeypatch, shell, tool, delivered):
    argv, _ = login_shell(shell, tmp_path)
    bin_dir, log, helper_dir, _ = _helper_sandbox(tmp_path)
    _stub(bin_dir / "id", f'case "$1" in -u) echo 1000;; -gn) echo {USER};; esac\n')
    sudo = bin_dir / "sudo"
    _stub(sudo, '[ "$1" != sh ] || { shift; exec sh "$@"; }\n' + sudo.read_text().split("\n", 1)[1])
    monkeypatch.setattr(host_setup, "_KEY_OPTIONS", host_setup._KEY_OPTIONS.replace(host_setup._PROC_COMMS, NO_PROCESSES))
    _, long_command = build_setup_script(USER, KEY, sudo=True, helpers=[_shield()], helper_dir=str(helper_dir))
    body = (long_command + "\n").encode()
    served = tmp_path / "served.sh"
    served.write_bytes(body if delivered == "echt" else body.replace(b"Fertig.", b"Fertig!"))
    url = f"{BASE}{setup_links.ROUTE}{'T' * 43}"
    # Attrappen für curl und wget: liefern die Datei an den Pfad hinter -o bzw. -qO, nur für genau diese Adresse.
    _stub(bin_dir / "curl", f'[ "$1 $2 $4" = "-fsS -o {url}" ] || exit 22\ncp "{served}" "$3"\n')
    _stub(bin_dir / "wget", f'[ "$1 $3" = "-qO {url}" ] || exit 1\ncp "{served}" "$2"\n')
    curl, wget = host_setup.short_setup_commands(url, hashlib.sha256(body).hexdigest())
    temp = tmp_path / "tmp"
    temp.mkdir()
    env = {**os.environ, "PATH": f"{bin_dir}:/usr/bin:/bin", "LC_ALL": "C.UTF-8", "TMPDIR": str(temp)}
    done = subprocess.run([*argv, "-c", curl if tool == "curl" else wget], capture_output=True, text=True, env=env, timeout=60)
    keys = tmp_path / "home/.ssh/authorized_keys"
    if delivered == "echt":
        assert done.returncode == 0, done.stdout + done.stderr
        assert "Fertig." in done.stdout
        assert keys.read_text() == f"restrict,pty {KEY}\n"
        assert (helper_dir / "shield-root").exists()
    else:
        assert "Fertig" not in done.stdout, "verändertes Skript läuft nicht"
        assert not keys.exists() and not (helper_dir / "shield-root").exists()
        assert "FAILED" in done.stdout + done.stderr
    assert list(temp.iterdir()) == [], "die geladene Datei wird gelöscht"
    assert "useradd" not in log.read_text()
