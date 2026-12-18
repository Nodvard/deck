"""Nginx Proxy Manager durch den echten Kern: Laden, Einstellungen, Routen, Kacheln, Aktionen über das Gate und der
tägliche Zertifikats-Wächter. Nginx Proxy Manager ist ein Nachbau hinter `httpx.MockTransport`."""

from __future__ import annotations

import asyncio
import json
import logging
import sys
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from nodvard_deck.core import vault
from nodvard_deck.core.cron import cron_trigger
from nodvard_deck.ext.runtime import get_extension_runtime
from nodvard_deck.models import (
    Action,
    AuditEntry,
    ExtensionRecord,
    Notification,
    NotificationDelivery,
    Secret,
)
from nodvard_deck.services import extensions as extensions_service
from nodvard_deck.services import jobs as jobs_service
from nodvard_deck.services import notifications as notifications_service
from nodvard_sdk.capabilities import NotificationChannel
from sqlalchemy import select

from extension_test_support import enable_module

REPO_EXTENSIONS_DIR = Path(__file__).resolve().parents[2] / "extensions"
NPM_URL = "http://npm.test:81"
NPM_PASSWORD = "npm-geheim-456"


@pytest.fixture(autouse=True)
def _cleanup_sys_path():
    before = list(sys.path)
    yield
    sys.path[:] = before
    for name in list(sys.modules):
        if name.startswith(("nodvard_deck_ext_", "lattice_ext_")):
            del sys.modules[name]


def _body(request: httpx.Request) -> dict:
    return json.loads(request.content) if request.content else {}


def _expiry(days: float) -> str:
    return (datetime.now(timezone.utc) + timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S.000Z")


class FakeServers:
    """Nginx Proxy Manager im Kleinen."""

    def __init__(self, host: str = "npm.test") -> None:
        self.host = host
        self.requests: list[httpx.Request] = []
        self.down: set[str] = set()
        self.npm_tokens: set[str] = set()
        self.npm_calls: list[str] = []
        self.hosts = [
            {"id": 1, "domain_names": ["cloud.home.example"], "forward_scheme": "http", "forward_host": "192.168.1.85", "forward_port": 8080,
             "certificate_id": 11, "ssl_forced": True, "enabled": True, "meta": {"nginx_online": True}},
            {"id": 2, "domain_names": ["nas.home.example", "fotos.home.example"], "forward_scheme": "https", "forward_host": "192.168.1.10",
             "forward_port": 5001, "certificate_id": 12, "ssl_forced": True, "enabled": True, "meta": {}},
            {"id": 3, "domain_names": ["alt.home.example"], "forward_scheme": "http", "forward_host": "192.168.1.20", "forward_port": 80,
             "certificate_id": 13, "ssl_forced": False, "enabled": False, "meta": {}},
        ]
        self.certs = [
            {"id": 11, "provider": "letsencrypt", "nice_name": "cloud.home.example", "domain_names": ["cloud.home.example"], "expires_on": _expiry(60)},
            {"id": 12, "provider": "letsencrypt", "nice_name": "nas.home.example", "domain_names": ["nas.home.example", "fotos.home.example"], "expires_on": _expiry(5.5)},
            {"id": 13, "provider": "other", "nice_name": "Altes Zertifikat", "domain_names": ["alt.home.example"], "expires_on": _expiry(-3.5)},
        ]

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.host in self.down:
            raise httpx.ConnectError("[Errno 111] Connection refused")
        if request.url.host == self.host:
            return self._npm(request)
        return httpx.Response(404)

    def _npm(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/tokens":
            body = _body(request)
            if (body.get("identity"), body.get("secret")) != ("admin@home.example", NPM_PASSWORD):
                return httpx.Response(401, json={"error": {"code": 401, "message": "Invalid email or password"}})
            token = f"jwt-{len(self.npm_tokens) + 1}"
            self.npm_tokens.add(token)
            return httpx.Response(200, json={"token": token, "expires": _expiry(1)})
        if request.headers.get("Authorization", "")[7:] not in self.npm_tokens:
            return httpx.Response(401, json={"error": {"code": 401, "message": "Unauthorized"}})
        if path == "/api/nginx/proxy-hosts":
            return httpx.Response(200, json=self.hosts)
        if path == "/api/nginx/certificates":
            return httpx.Response(200, json=self.certs)
        for host in self.hosts:
            for verb, value in (("enable", True), ("disable", False)):
                if path == f"/api/nginx/proxy-hosts/{host['id']}/{verb}":
                    self.npm_calls.append(f"{verb} {host['id']}")
                    if host["enabled"] == value:
                        return httpx.Response(400, json={"error": {"code": 400, "message": f"Host is already {verb}d"}})
                    host["enabled"] = value
                    return httpx.Response(200, json=True)
        return httpx.Response(404, json={"error": {"code": 404, "message": "Not Found"}})


async def _login(client, username="owner1", password="correct-horse-battery") -> dict:
    await client.post("/api/v1/auth/bootstrap", json={"username": username, "password": password, "setup_code": "TEST-CODE-2345"})
    login = await client.post("/api/v1/auth/login", json={"username": username, "password": password})
    assert login.status_code == 200, login.text
    return {"Authorization": f"Bearer {login.json()['access_token']}"}


async def _enable(client, db_session, test_settings) -> tuple[dict, FakeServers]:
    test_settings.extensions_dir = REPO_EXTENSIONS_DIR
    await extensions_service.discover_and_sync(db_session, test_settings)
    headers = await _login(client)
    enabled = await enable_module(client, "/api/v1/extensions/npm/enable", headers=headers)
    assert enabled.status_code == 200, enabled.text

    fake = FakeServers()
    http = get_extension_runtime().loaded["npm"].ctx.http
    await _mock_npm_http(http, fake.handler)
    return headers, fake


async def _mock_npm_http(http, handler) -> None:
    for pooled in http._cookie_free_clients.values():
        await pooled.aclose()
    http._cookie_free_clients = {
        insecure_tls: httpx.AsyncClient(transport=httpx.MockTransport(handler))
        for insecure_tls in (False, True)
    }


async def _configure(client, headers, **overrides) -> None:
    values = {"url": NPM_URL, "identity": "admin@home.example", **overrides}
    saved = await client.put("/api/v1/extensions/npm/settings", json={"current_password": "correct-horse-battery", "values": values}, headers=headers)
    assert saved.status_code == 200, saved.text
    res = await client.put(
        "/api/v1/extensions/npm/secrets", json={"current_password": "correct-horse-battery", "label": "network-npm-password", "value": NPM_PASSWORD}, headers=headers,
    )
    assert res.status_code == 204, res.text


async def _replace_unannounced(db_session, test_settings, value: str) -> None:
    secret = (await db_session.execute(select(Secret).where(Secret.label == "network-npm-password"))).scalar_one()
    await vault.replace_secret_value(db_session, vault.load_keyring(test_settings), secret.id, value)
    await db_session.commit()


async def _approve(client, headers, action_id: str) -> dict:
    res = await client.post(f"/api/v1/actions/{action_id}/approve", headers=headers)
    assert res.status_code == 200, res.text
    return res.json()


# ---------------------------------------------------------------------------
# Laden, Katalog, "nicht eingerichtet"
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_npm_is_discovered_disabled_and_loads_cleanly(client, db_session, test_settings):
    test_settings.extensions_dir = REPO_EXTENSIONS_DIR
    await extensions_service.discover_and_sync(db_session, test_settings)
    record = await db_session.get(ExtensionRecord, "npm")
    assert record is not None and record.state == "disabled"
    assert record.manifest["stage"] == "beta"

    headers, _ = await _enable(client, db_session, test_settings)
    assert record.state == "enabled", record.last_error
    assert "npm" in get_extension_runtime().loaded

    pages = (await client.get("/api/v1/pages", headers=headers)).json()
    page = next(p for p in pages if p["ext_id"] == "npm")
    assert (page["path"], page["component"], page["title"]) == ("/npm", "NpmPage", "Nginx Proxy Manager")
    widgets = {w["id"]: w for w in (await client.get("/api/v1/widgets", headers=headers)).json() if w["ext_id"] == "npm"}
    assert set(widgets) == {"certificates"}
    assert widgets["certificates"]["view"]["item"]["badge"] == {"text": "{{ label }}", "tone": "{{ tone }}"}

    bundle = await client.get("/api/v1/extensions/npm/frontend/index.js")
    assert bundle.status_code == 200
    assert "NpmPage" in bundle.text


@pytest.mark.asyncio
async def test_nothing_configured_is_reported_cleanly_everywhere(client, db_session, test_settings):
    headers, fake = await _enable(client, db_session, test_settings)

    npm = (await client.get("/api/v1/ext/npm/summary", headers=headers)).json()
    assert npm["state"] == "not_configured" and npm["hosts"] == []
    certs = (await client.get("/api/v1/ext/npm/widgets/certificates", headers=headers)).json()
    assert certs["data"][0]["title"] == "Nginx Proxy Manager nicht eingerichtet"

    enable = await client.post("/api/v1/ext/npm/hosts/1/enable", headers=headers)
    assert enable.status_code == 409

    health = await get_extension_runtime().loaded["npm"].instance.health(get_extension_runtime().loaded["npm"].ctx)
    assert health.healthy is False and "noch nicht eingerichtet" in health.message
    assert fake.requests == [], "ohne Einstellungen wird nichts angefragt"
    assert (await db_session.execute(select(Action))).scalars().all() == []


@pytest.mark.asyncio
async def test_npm_with_address_but_without_password_says_what_is_missing(client, db_session, test_settings):
    headers, fake = await _enable(client, db_session, test_settings)
    saved = await client.put(
        "/api/v1/extensions/npm/settings",
        json={"current_password": "correct-horse-battery", "values": {"url": NPM_URL, "identity": "admin@home.example"}}, headers=headers,
    )
    assert saved.status_code == 200, saved.text
    npm = (await client.get("/api/v1/ext/npm/summary", headers=headers)).json()
    assert npm["state"] == "not_configured"
    assert "fehlt noch das Passwort" in npm["message"]
    assert fake.requests == []


@pytest.mark.asyncio
async def test_npmplus_does_not_start_login_over_http(client, db_session, test_settings):
    headers, fake = await _enable(client, db_session, test_settings)
    await _configure(client, headers, login_type="npmplus")
    response = await client.get("/api/v1/ext/npm/summary", headers=headers)
    assert response.status_code == 200
    status = response.json()
    assert status["state"] == "not_configured" and status["invalid"]
    assert "https://" in status["message"]
    assert fake.requests == []


@pytest.mark.asyncio
async def test_widget_meta_says_not_configured_only_when_nothing_usable_is_entered(client, db_session, test_settings):
    headers, fake = await _enable(client, db_session, test_settings)

    async def widget() -> dict:
        res = await client.get("/api/v1/ext/npm/widgets/certificates", headers=headers)
        assert res.status_code == 200, res.text
        return res.json()

    async def save(values: dict) -> None:
        res = await client.put("/api/v1/extensions/npm/settings", json={"current_password": "correct-horse-battery", "values": values}, headers=headers)
        assert res.status_code == 200, res.text

    # Nichts eingetragen: die Übersicht darf die Kachel ausblenden; die Textzeile bleibt für ältere Oberflächen.
    body = await widget()
    assert body["meta"] == {"state": "not_configured"} and body["data"][0]["label"] == "nicht eingerichtet"

    # Eine eingetragene, aber unbrauchbare Adresse ist ein Fehler und bleibt sichtbar.
    await save({"url": "ftp://npm.test", "identity": "admin@home.example"})
    body = await widget()
    assert body["meta"] == {"state": "error"} and "ist ungültig" in body["data"][0]["subtitle"]

    # Eine gültige Adresse gilt als eingerichtet, auch wenn der Nginx Proxy Manager nicht antwortet.
    await _configure(client, headers)
    fake.down.add("npm.test")
    assert (await widget())["meta"] == {"state": "unreachable"}
    fake.down.clear()
    assert (await widget())["meta"] == {"state": "ok"}


@pytest.mark.asyncio
async def test_routes_reject_anonymous_and_viewers_cannot_propose(client, db_session, test_settings):
    headers, fake = await _enable(client, db_session, test_settings)
    await _configure(client, headers)
    routes = [
        ("GET", "/api/v1/ext/npm/summary"),
        ("GET", "/api/v1/ext/npm/widgets/certificates"),
        ("POST", "/api/v1/ext/npm/hosts/1/enable"),
        ("POST", "/api/v1/ext/npm/hosts/1/disable"),
    ]
    results = {f"{m} {p}": (await client.request(m, p, json={"minutes": 5})).status_code for m, p in routes}
    assert results == {key: 401 for key in results}

    roles = {r["name"]: r["id"] for r in (await client.get("/api/v1/roles", headers=headers)).json()}
    created = await client.post(
        "/api/v1/users", json={"username": "gast", "password": "gast-passwort-1", "role_ids": [roles["viewer"]]}, headers=headers,
    )
    assert created.status_code == 201, created.text
    login = await client.post("/api/v1/auth/login", json={"username": "gast", "password": "gast-passwort-1"})
    viewer = {"Authorization": f"Bearer {login.json()['access_token']}"}
    assert (await client.get("/api/v1/ext/npm/summary", headers=viewer)).status_code == 200
    assert (await client.post("/api/v1/ext/npm/hosts/1/disable", headers=viewer)).status_code == 403
    assert (await db_session.execute(select(Action))).scalars().all() == []
    assert fake.npm_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("action_type", "payload", "error"),
    [
        ("network.npm_host_disable", {"host_id": "1; rm -rf /"}, "ganze Zahl"),
        ("network.npm_host_disable", {"host_id": 0}, "unbekannte Nummer"),
        ("network.npm_host_enable", {}, "ganze Zahl"),
        ("network.npm_host_enable", {"host_id": 1.0}, "ganze Zahl"),
    ],
)
async def test_executor_rejects_forged_payloads(client, db_session, test_settings, action_type, payload, error):
    """Der Payload liegt zwischen Vorschlag und Ausfuehrung in der DB -- der Executor
    prueft ihn deshalb selbst noch einmal, statt ihm zu trauen."""
    from nodvard_sdk import Actor, Risk
    from nodvard_sdk.actions import ActionRequest

    from nodvard_deck.core.known_actors import known_while
    from nodvard_deck.models import User

    headers, fake = await _enable(client, db_session, test_settings)
    await _configure(client, headers)
    ctx = get_extension_runtime().loaded["npm"].ctx
    user = await db_session.scalar(select(User).where(User.is_owner.is_(True)))
    with known_while([("user", user.id)]):
        decision = await ctx.actions.propose(ActionRequest(
            action_type=action_type, payload=payload, risk=Risk.LOW, proposed_by=Actor.user(user.id), reason="Test",
        ))
    approved = await _approve(client, headers, decision.action_id)
    assert approved["status"] == "failed", approved
    assert error in approved["result"]["error"]
    assert fake.npm_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("location", "sentence"),
    [
        ("https://angreifer.example/login", "leitet auf eine andere Adresse um (HTTP 302)."),
        # Ungueltiger Punycode-Name: httpx scheitert beim Zusammenbauen der Weiterleitung mit einem
        # `ValueError` (idna), dessen Text Teile des fremden Namens nennt.
        ("http://xn--angreifer-ey9f.example/login", "leitet auf eine andere Adresse um."),
    ],
)
async def test_redirects_are_clean_states_and_never_show_the_foreign_address(
    client, db_session, test_settings, caplog, location, sentence
):
    caplog.set_level(logging.INFO)
    headers, _ = await _enable(client, db_session, test_settings)
    await _configure(client, headers)
    seen: list[httpx.Request] = []

    def redirect(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(302, headers={"Location": location})

    loaded = get_extension_runtime().loaded["npm"]
    await _mock_npm_http(loaded.ctx.http, redirect)

    npm_res = await client.get("/api/v1/ext/npm/summary", headers=headers)
    assert npm_res.status_code == 200, npm_res.text
    npm = npm_res.json()
    assert npm["state"] == "unreachable"
    assert npm["message"].startswith(f"Nginx Proxy Manager {sentence}")
    widget = await client.get("/api/v1/ext/npm/widgets/certificates", headers=headers)
    assert widget.status_code == 200 and "leitet auf eine andere Adresse um" in widget.text, widget.text
    proposed = await client.post("/api/v1/ext/npm/hosts/1/disable", headers=headers)
    assert proposed.status_code == 502 and "leitet auf eine andere Adresse um" in proposed.json()["detail"]
    health = await loaded.instance.health(loaded.ctx)
    assert health.healthy is False
    watch = await get_extension_runtime().scheduler.get("npm", "cert-watch")()
    assert "leitet auf eine andere Adresse um" in watch["skipped"]
    everything = json.dumps([npm, widget.text, proposed.text, health.message, watch]) + caplog.text
    assert "angreifer" not in everything.lower()
    assert "Traceback" not in caplog.text
    assert all(r.url.host != "angreifer.example" for r in seen)


# ---------------------------------------------------------------------------
# Nginx Proxy Manager
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_npm_hosts_certificates_and_widget(client, db_session, test_settings):
    headers, fake = await _enable(client, db_session, test_settings)
    await _configure(client, headers)

    body = (await client.get("/api/v1/ext/npm/summary", headers=headers)).json()
    assert body["state"] == "ok", body
    assert body["summary"] == {"hosts": 3, "hosts_enabled": 2, "certificates": 3, "certificates_warn": 1, "certificates_expired": 1}
    assert [h["domains"][0] for h in body["hosts"]] == ["alt.home.example", "cloud.home.example", "nas.home.example"]
    nas = next(h for h in body["hosts"] if h["id"] == 2)
    assert nas["target"] == "https://192.168.1.10:5001"
    assert nas["certificate"]["status"] == "warn"
    assert nas["certificate"]["days_text"] == "noch 5 Tage"
    assert [c["status"] for c in body["certificates"]] == ["expired", "warn", "ok"], "dringendste zuerst"

    rows = (await client.get("/api/v1/ext/npm/widgets/certificates", headers=headers)).json()["data"]
    assert [(r["title"], r["label"], r["tone"]) for r in rows] == [
        ("Altes Zertifikat", "abgelaufen", "danger"),
        ("nas.home.example", "läuft bald ab", "warn"),
    ]
    assert "abgelaufen (seit 3 Tagen)" in rows[0]["subtitle"]
    assert rows[0]["subtitle"].count("abgelaufen") == 1

    # Alles erneuert -> eine gruene Zeile statt einer leeren Kachel.
    for cert in fake.certs:
        cert["expires_on"] = _expiry(80)
    rows = (await client.get("/api/v1/ext/npm/widgets/certificates", headers=headers)).json()["data"]
    assert len(rows) == 1 and rows[0]["tone"] == "good" and rows[0]["title"].startswith("Alle Zertifikate gültig")
    assert sum(1 for r in fake.requests if r.url.path == "/api/tokens") == 1


@pytest.mark.asyncio
async def test_npm_disable_host_through_the_gate(client, db_session, test_settings):
    headers, fake = await _enable(client, db_session, test_settings)
    await _configure(client, headers)

    proposed = await client.post("/api/v1/ext/npm/hosts/2/disable", headers=headers)
    assert proposed.status_code == 200, proposed.text
    body = proposed.json()
    assert (body["status"], body["risk"]) == ("proposed", "medium")
    assert fake.npm_calls == []

    approved = await _approve(client, headers, body["action_id"])
    assert approved["status"] == "succeeded", approved
    assert fake.npm_calls == ["disable 2"]
    assert approved["result"]["output"] == "„nas.home.example, fotos.home.example“ ist jetzt ausgeschaltet."
    assert approved["payload"] == {"host_id": 2}
    assert "nas.home.example" in approved["reason"]

    # Schon aus -> kein zweiter Vorschlag; unbekannter Host -> 404.
    again = await client.post("/api/v1/ext/npm/hosts/2/disable", headers=headers)
    assert again.status_code == 409 and "schon ausgeschaltet" in again.json()["detail"]
    assert (await client.post("/api/v1/ext/npm/hosts/99/enable", headers=headers)).status_code == 404
    assert (await client.post("/api/v1/ext/npm/hosts/0/enable", headers=headers)).status_code == 422

    enable = (await client.post("/api/v1/ext/npm/hosts/2/enable", headers=headers)).json()
    approved = await _approve(client, headers, enable["action_id"])
    assert approved["status"] == "succeeded"
    assert fake.npm_calls == ["disable 2", "enable 2"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("code", "message", "status", "result"), [
    (400, "Name already in use", "failed", {"error": "Nginx Proxy Manager meldet einen Fehler (HTTP 400)."}),
    (404, "Not Found", "failed", {"error": "Proxy-Host 3 gibt es im Nginx Proxy Manager nicht (mehr)."}),
])
async def test_npm_enable_host_response_through_the_gate(client, db_session, test_settings, code, message, status, result):
    headers, fake = await _enable(client, db_session, test_settings)
    await _configure(client, headers)
    proposed = await client.post("/api/v1/ext/npm/hosts/3/enable", headers=headers)
    assert proposed.status_code == 200, proposed.text

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/nginx/proxy-hosts/3/enable":
            return httpx.Response(code, json={"error": {"code": code, "message": message}})
        return fake.handler(request)

    await _mock_npm_http(get_extension_runtime().loaded["npm"].ctx.http, handler)
    approved = await _approve(client, headers, proposed.json()["action_id"])
    assert approved["status"] == status, approved
    for key, value in result.items():
        assert approved["result"][key] == value


@pytest.mark.asyncio
@pytest.mark.parametrize(("verb", "host_id", "enabled", "output"), [
    ("enable", 3, True, "„alt.home.example“ war schon eingeschaltet."),
    ("disable", 1, 0, "„cloud.home.example“ war schon ausgeschaltet."),
])
async def test_npm_host_switched_between_proposal_and_approval(client, db_session, test_settings, verb, host_id, enabled, output):
    headers, fake = await _enable(client, db_session, test_settings)
    await _configure(client, headers)
    proposed = await client.post(f"/api/v1/ext/npm/hosts/{host_id}/{verb}", headers=headers)
    assert proposed.status_code == 200 and proposed.json()["status"] == "proposed", proposed.text

    host = next(h for h in fake.hosts if h["id"] == host_id)
    host["enabled"] = enabled

    approved = await _approve(client, headers, proposed.json()["action_id"])
    assert approved["status"] == "succeeded", approved
    assert fake.npm_calls == [f"{verb} {host_id}"]
    assert approved["result"]["detail"] == {"host_id": host_id, "changed": False}
    assert approved["result"]["output"] == output


@pytest.mark.asyncio
@pytest.mark.parametrize(("verb", "host_id", "listed_hosts"), [
    ("enable", 3, [{"id": 3, "enabled": False}]),
    ("disable", 1, [{"id": 1, "enabled": True}]),
    ("disable", 1, [{"id": 1}]),
    ("disable", 1, [{"id": 1, "enabled": "unbekannt"}]),
    ("disable", 1, [{"id": 2, "enabled": False}]),
    ("disable", 1, None),
], ids=["still-disabled", "still-enabled", "missing-state", "invalid-state", "missing-host", "unavailable"])
async def test_npm_already_switched_response_requires_confirmation(client, db_session, test_settings, verb, host_id, listed_hosts):
    headers, fake = await _enable(client, db_session, test_settings)
    await _configure(client, headers)
    proposed = await client.post(f"/api/v1/ext/npm/hosts/{host_id}/{verb}", headers=headers)
    assert proposed.status_code == 200 and proposed.json()["status"] == "proposed", proposed.text

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == f"/api/nginx/proxy-hosts/{host_id}/{verb}":
            return httpx.Response(400, json={"error": {"message": f"Host is already {verb}d"}})
        if request.url.path == "/api/nginx/proxy-hosts":
            if listed_hosts is None:
                return httpx.Response(503)
            return httpx.Response(200, json=listed_hosts)
        return fake.handler(request)

    await _mock_npm_http(get_extension_runtime().loaded["npm"].ctx.http, handler)
    approved = await _approve(client, headers, proposed.json()["action_id"])
    assert approved["status"] == "failed", approved
    assert approved["result"]["error"] == f"Nginx Proxy Manager hat den Zielzustand für Proxy-Host {host_id} nicht bestätigt."


@pytest.mark.asyncio
async def test_connection_test_checks_the_password_now_in_the_vault(client, db_session, test_settings):
    headers, fake = await _enable(client, db_session, test_settings)
    await _configure(client, headers)
    assert (await client.get("/api/v1/ext/npm/summary", headers=headers)).json()["state"] == "ok"
    await _replace_unannounced(db_session, test_settings, "falsch")
    assert fake.npm_tokens == {"jwt-1"}, "das alte Token gilt bei NPM noch"

    tested = (await client.post("/api/v1/extensions/npm/test", headers=headers)).json()
    assert tested["ok"] is False and "Passwort" in tested["message"], tested

    await _replace_unannounced(db_session, test_settings, NPM_PASSWORD)
    tested = (await client.post("/api/v1/extensions/npm/test", headers=headers)).json()
    assert tested["ok"] is True, tested
    assert sum(1 for r in fake.requests if r.url.path == "/api/tokens") == 3


@pytest.mark.asyncio
async def test_connection_test_keeps_the_login_rate_limit_for_its_target(client, db_session, test_settings):
    headers, _ = await _enable(client, db_session, test_settings)
    await _configure(client, headers)
    login_targets = []

    def rate_limited(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/tokens"
        login_targets.append(request.url.host)
        return httpx.Response(429, headers={"Retry-After": "180"})

    await _mock_npm_http(get_extension_runtime().loaded["npm"].ctx.http, rate_limited)

    async def check_connection() -> None:
        tested = await client.post("/api/v1/extensions/npm/test", headers=headers)
        assert tested.status_code == 200
        result = tested.json()
        assert result["ok"] is False and "zu viele Anmeldeversuche" in result["message"]

    await check_connection()
    await check_connection()
    assert login_targets == ["npm.test"]

    await _configure(client, headers, url="http://new-npm.test:81")
    await check_connection()
    await _configure(client, headers, url="http://NPM.test:81/nginx/proxy")
    await check_connection()
    assert login_targets == ["npm.test", "new-npm.test"]


@pytest.mark.asyncio
async def test_a_new_password_in_the_vault_drops_the_old_token(client, db_session, test_settings):
    headers, _ = await _enable(client, db_session, test_settings)
    await _configure(client, headers)
    assert (await client.get("/api/v1/ext/npm/summary", headers=headers)).json()["state"] == "ok"
    body = {"current_password": "correct-horse-battery", "label": "network-npm-password", "value": "falsch"}
    assert (await client.put("/api/v1/extensions/npm/secrets", json=body, headers=headers)).status_code == 204

    npm = (await client.get("/api/v1/ext/npm/summary", headers=headers)).json()
    assert npm["state"] != "ok" and "Passwort" in npm["message"], npm


@pytest.mark.asyncio
async def test_npm_unreachable_is_a_clean_state_and_blocks_proposals(client, db_session, test_settings):
    headers, fake = await _enable(client, db_session, test_settings)
    await _configure(client, headers)
    fake.down.add("npm.test")

    body = (await client.get("/api/v1/ext/npm/summary", headers=headers)).json()
    assert body["state"] == "unreachable" and body["hosts"] == []
    rows = (await client.get("/api/v1/ext/npm/widgets/certificates", headers=headers)).json()["data"]
    assert rows[0]["title"] == "Nginx Proxy Manager nicht erreichbar" and rows[0]["tone"] == "danger"
    res = await client.post("/api/v1/ext/npm/hosts/1/disable", headers=headers)
    assert res.status_code == 502
    assert "nicht erreichbar" in res.json()["detail"]

    health = await get_extension_runtime().loaded["npm"].instance.health(get_extension_runtime().loaded["npm"].ctx)
    assert health.healthy is False and "Nginx Proxy Manager" in health.message


@pytest.mark.asyncio
async def test_npm_fehler_ohne_text_liefert_trotzdem_einen_grund(client, db_session, test_settings, monkeypatch):
    """Ein 502 mit leerem `detail` sieht fuer die Seite wie eine Proxy-Fehlerseite aus
    ("Server gerade nicht erreichbar"). Deshalb bekommt es mindestens den Namen des Fehlers."""
    headers, _fake = await _enable(client, db_session, test_settings)
    await _configure(client, headers)
    npm = sys.modules["nodvard_deck_ext_npm.client"]

    async def kaputt(self, certificates=None):
        raise npm.NpmError("")

    monkeypatch.setattr(npm.NpmClient, "proxy_hosts", kaputt)
    res = await client.post("/api/v1/ext/npm/hosts/1/disable", headers=headers)
    assert res.status_code == 502
    assert res.json()["detail"] == "NpmError"


# ---------------------------------------------------------------------------
# Zertifikats-Waechter
# ---------------------------------------------------------------------------


async def _cert_notifications(db_session) -> list[tuple[str, str]]:
    from nodvard_deck.models import Notification as NotificationRow

    rows = (await db_session.execute(
        select(NotificationRow).where(NotificationRow.source_ext_id == "npm").order_by(NotificationRow.ts)
    )).scalars().all()
    return [(r.severity, r.title) for r in rows]


@pytest.mark.asyncio
async def test_short_lived_certificate_stays_quiet_until_renewal_is_due(client, db_session, test_settings):
    headers, fake = await _enable(client, db_session, test_settings)
    await _configure(client, headers)
    now = datetime.now(timezone.utc).replace(microsecond=0)
    start = now - timedelta(days=1)
    end = start + timedelta(days=6)
    cert = {
        "id": 11, "provider": "letsencrypt", "nice_name": "cloud.home.example",
        "domain_names": ["cloud.home.example"], "expires_on": end.isoformat(),
        "meta": {"letsencrypt_certificate": {"dates": {"from": start.timestamp(), "to": end.timestamp()}}},
    }
    fake.certs = [cert]
    loaded = get_extension_runtime().loaded["npm"]
    certwatch = sys.modules["nodvard_deck_ext_npm.certwatch"]

    summary = (await client.get("/api/v1/ext/npm/summary", headers=headers)).json()
    assert summary["summary"]["certificates_warn"] == 0
    assert next(h for h in summary["hosts"] if h["id"] == 1)["certificate"]["status"] == "ok"
    rows = (await client.get("/api/v1/ext/npm/widgets/certificates", headers=headers)).json()["data"]
    assert rows[0]["title"] == "Alle Zertifikate gültig" and rows[0]["tone"] == "good"
    assert (await certwatch.run_cert_watch(loaded.ctx, loaded.instance._service, now=now))["notified"] == 0
    assert await _cert_notifications(db_session) == []

    due = end - timedelta(days=1)
    assert (await certwatch.run_cert_watch(loaded.ctx, loaded.instance._service, now=due))["notified"] == 1
    assert await _cert_notifications(db_session) == [("warning", "Zertifikat läuft bald ab: cloud.home.example")]
    assert (await certwatch.run_cert_watch(loaded.ctx, loaded.instance._service, now=due))["notified"] == 0
    assert (await certwatch.run_cert_watch(loaded.ctx, loaded.instance._service, now=end))["notified"] == 1
    assert ("critical", "Zertifikat abgelaufen: cloud.home.example") in await _cert_notifications(db_session)

    cert["expires_on"] = (end + timedelta(days=6)).isoformat()
    cert["meta"]["letsencrypt_certificate"]["dates"] = {"from": end.timestamp(), "to": (end + timedelta(days=6)).timestamp()}
    assert (await certwatch.run_cert_watch(loaded.ctx, loaded.instance._service, now=end))["notified"] == 0


@pytest.mark.asyncio
async def test_scheduled_watch_warns_before_a_two_day_certificate_expires(client, db_session, test_settings):
    headers, fake = await _enable(client, db_session, test_settings)
    await _configure(client, headers)
    end = datetime(2026, 12, 12, 3, tzinfo=UTC)
    start = end - timedelta(days=2)
    fake.certs = [{
        "id": 11, "provider": "letsencrypt", "domain_names": ["cloud.home.example"], "expires_on": end.isoformat(),
        "meta": {"letsencrypt_certificate": {"dates": {"from": start.timestamp(), "to": end.timestamp()}}},
    }]
    loaded = get_extension_runtime().loaded["npm"]
    certwatch = sys.modules["nodvard_deck_ext_npm.certwatch"]
    trigger = cron_trigger(certwatch.CertWatchJob.schedule, timezone=UTC)
    first = trigger.get_next_fire_time(None, end - timedelta(hours=16))
    assert first is not None and first < end
    assert (await certwatch.run_cert_watch(loaded.ctx, loaded.instance._service, now=first))["notified"] == 1
    next_run = trigger.get_next_fire_time(first, first + timedelta(seconds=1))
    assert next_run.date() == first.date()
    assert (await certwatch.run_cert_watch(loaded.ctx, loaded.instance._service, now=next_run))["notified"] == 0
    assert [severity for severity, _ in await _cert_notifications(db_session)] == ["warning"]


@pytest.mark.asyncio
async def test_cert_watch_notifies_once_per_certificate_and_day(client, db_session, test_settings):
    headers, _fake = await _enable(client, db_session, test_settings)
    await _configure(client, headers)
    loaded = get_extension_runtime().loaded["npm"]
    handler = get_extension_runtime().scheduler.get("npm", "cert-watch")
    assert handler is not None

    assert (await handler())["notified"] == 2
    assert (await handler())["notified"] == 0, "am selben Tag keine zweite Meldung"
    notes = await _cert_notifications(db_session)
    assert sorted(notes) == [("critical", "Zertifikat abgelaufen: Altes Zertifikat"), ("warning", "Zertifikat läuft bald ab: nas.home.example")]

    certwatch = sys.modules["nodvard_deck_ext_npm.certwatch"]
    tomorrow = datetime.now(timezone.utc) + timedelta(days=1)
    result = await certwatch.run_cert_watch(loaded.ctx, loaded.instance._service, now=tomorrow)
    assert result["notified"] == 2, "am naechsten Tag wieder, solange nicht erneuert"

    # Abschaltbar in den Einstellungen.
    saved = await client.put(
        "/api/v1/extensions/npm/settings",
        json={"current_password": "correct-horse-battery", "values": {"url": NPM_URL, "identity": "admin@home.example", "notify_expiring": False}}, headers=headers,
    )
    assert saved.status_code == 200
    assert (await certwatch.run_cert_watch(loaded.ctx, loaded.instance._service, now=tomorrow + timedelta(days=1)))["notified"] == 0


async def test_cert_watch_limits_certificate_count(client, db_session, test_settings):
    headers, fake = await _enable(client, db_session, test_settings)
    await _configure(client, headers)
    sample = fake.certs[0]
    fake.certs = [dict(sample, id=index) for index in range(1, 1001)]

    handler = get_extension_runtime().scheduler.get("npm", "cert-watch")
    assert await handler() == {"checked": 1000, "notified": 0}


async def test_cert_watch_reports_certificate_limit_in_run_log(client, db_session, test_settings):
    headers, fake = await _enable(client, db_session, test_settings)
    await _configure(client, headers)
    fake.certs = [dict(fake.certs[0], id=index) for index in range(1, 1002)]

    ctx = get_extension_runtime().loaded["npm"].ctx
    run = await jobs_service.get_run(db_session, await ctx.scheduler.trigger("cert-watch"))

    message = "Nginx Proxy Manager hat mehr als 1000 Zertifikate geliefert."
    assert (run.status, run.error) == ("failed", message)
    assert message in Path(run.output_ref).read_text(encoding="utf-8")
    assert await _cert_notifications(db_session) == []


async def test_npm_keeps_proxy_hosts_when_certificate_limit_is_exceeded(client, db_session, test_settings):
    headers, fake = await _enable(client, db_session, test_settings)
    await _configure(client, headers)
    fake.certs = [dict(fake.certs[-1], id=index) for index in range(1, 1002)]

    response = await client.get("/api/v1/ext/npm/summary", headers=headers)
    assert response.status_code == 200
    status = response.json()
    message = "Nginx Proxy Manager hat mehr als 1000 Zertifikate geliefert."
    assert (status["state"], status["message"]) == ("ok", None)
    assert status["summary"] == {
        "hosts": 3, "hosts_enabled": 2, "certificates": 0, "certificates_warn": 0, "certificates_expired": 0,
    }
    assert {host["id"] for host in status["hosts"]} == {1, 2, 3}
    assert status["proxy_summary"] == {"hosts": 3, "hosts_enabled": 2}
    assert status["certificates"] == []
    assert status["certificate_error"] == message
    alias = await client.get("/api/v1/ext/network/npm", headers=headers)
    assert alias.status_code == 200 and alias.json() == status
    widget = await client.get("/api/v1/ext/npm/widgets/certificates", headers=headers)
    assert widget.json()["data"][0]["title"] == "Zertifikate konnten nicht geprüft werden"
    assert widget.json()["data"][0]["subtitle"] == message


async def test_npm_connection_test_shows_certificate_limit(client, db_session, test_settings):
    headers, fake = await _enable(client, db_session, test_settings)
    await _configure(client, headers)
    fake.certs = [dict(fake.certs[-1], id=index) for index in range(1, 1002)]

    response = await client.post("/api/v1/extensions/npm/test", headers=headers)
    assert response.status_code == 200
    result = response.json()
    assert result["ok"] is True
    assert result["details"] == [{
        "name": "Nginx Proxy Manager",
        "ok": True,
        "message": "Nginx Proxy Manager hat mehr als 1000 Zertifikate geliefert.",
    }]


async def test_cert_watch_uses_no_marker_file_for_new_warnings(client, db_session, test_settings):
    headers, _ = await _enable(client, db_session, test_settings)
    await _configure(client, headers)
    runtime = get_extension_runtime()
    path = Path(str(runtime.loaded["npm"].ctx.data_dir)) / "cert-notified.json"

    assert (await runtime.scheduler.get("npm", "cert-watch")())["notified"] == 2
    assert not path.exists()
    assert len(await _cert_notifications(db_session)) == 2


@pytest.mark.parametrize("delete_history", [False, True])
@pytest.mark.parametrize("switch_instance", [False, True], ids=["same-instance", "new-instance"])
@pytest.mark.parametrize("proxy_hosts_down", [False, True])
async def test_cert_watch_restarts_after_cancellation_during_delivery(
    client, db_session, test_settings, delete_history, switch_instance, proxy_hosts_down,
):
    headers, fake = await _enable(client, db_session, test_settings)
    await _configure(client, headers)
    if proxy_hosts_down:
        npm_handler = fake._npm

        def npm(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/nginx/proxy-hosts":
                return httpx.Response(503)
            return npm_handler(request)

        fake._npm = npm
    runtime = get_extension_runtime()
    loaded = runtime.loaded["npm"]
    certwatch = sys.modules["nodvard_deck_ext_npm.certwatch"]
    service_class = type(loaded.instance._service)
    now = datetime.now(UTC)
    sending = asyncio.Event()
    interrupted = False
    deliveries = []

    class Channel:
        def __init__(self, channel_id):
            self.channel_id = channel_id

        async def send(self, notification):
            nonlocal interrupted
            if self.channel_id == "second" and not interrupted:
                interrupted = True
                sending.set()
                await asyncio.Future()
            deliveries.append((self.channel_id, notification))

    for channel_id in ("first", "second", "third"):
        runtime.capabilities.provide("test-ext", NotificationChannel, Channel(channel_id))
    task = asyncio.create_task(certwatch.run_cert_watch(loaded.ctx, loaded.instance._service, now=now))
    try:
        await asyncio.wait_for(sending.wait(), timeout=5)
        assert await _cert_notifications(db_session) == [("critical", "Zertifikat abgelaufen: Altes Zertifikat")]
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    [(channel, original)] = deliveries
    assert (channel, original.correlation_id) == ("first", "network-cert:13")
    if delete_history:
        notification_id = await db_session.scalar(
            select(Notification.id).where(Notification.correlation_id == original.correlation_id)
        )
        assert notification_id is not None
        assert await notifications_service.delete_notifications(db_session, [notification_id]) == 1
        await db_session.commit()
        assert await _cert_notifications(db_session) == []
    if switch_instance:
        other = FakeServers("other-npm.test")
        other.certs = [dict(fake.certs[-1], nice_name="Zertifikat der neuen Instanz", domain_names=["other.example"])]
        await _mock_npm_http(loaded.ctx.http, other.handler)
        await _configure(client, headers, url="http://other-npm.test:81")

        assert await certwatch.run_cert_watch(loaded.ctx, service_class(loaded.ctx), now=now) == {
            "checked": 1, "notified": 1,
        }
        assert (await certwatch.run_cert_watch(loaded.ctx, service_class(loaded.ctx), now=now))["notified"] == 0
        assert [(channel, notice.title) for channel, notice in deliveries[1:]] == [
            (channel, "Zertifikat abgelaufen: Zertifikat der neuen Instanz")
            for channel in ("first", "second", "third")
        ]
        return
    fake.certs[-1]["nice_name"] = "Umbenanntes Zertifikat"
    result = await certwatch.run_cert_watch(loaded.ctx, service_class(loaded.ctx), now=now)
    assert result == {"checked": 3, "notified": 1}
    assert (await certwatch.run_cert_watch(loaded.ctx, service_class(loaded.ctx), now=now))["notified"] == 0
    assert [(channel, notice.correlation_id) for channel, notice in deliveries] == [
        (channel, f"network-cert:{cert_id}")
        for cert_id in (13, 12) for channel in ("first", "second", "third")
    ]
    assert [notice for _, notice in deliveries[:3]] == [original] * 3
    expected_history = [("warning", "Zertifikat läuft bald ab: nas.home.example")]
    if not delete_history:
        expected_history.insert(0, ("critical", "Zertifikat abgelaufen: Altes Zertifikat"))
    assert sorted(await _cert_notifications(db_session)) == expected_history
    logged = (await db_session.execute(select(NotificationDelivery.channel_id, NotificationDelivery.status))).all()
    assert sorted(logged) == [(channel, "sent") for channel in ("first", "second", "third") for _ in expected_history]


async def test_cert_watch_tolerates_old_temporary_directory(client, db_session, test_settings):
    headers, _ = await _enable(client, db_session, test_settings)
    await _configure(client, headers)
    runtime = get_extension_runtime()
    path = Path(str(runtime.loaded["npm"].ctx.data_dir)) / "cert-notified.json.tmp"
    path.mkdir(parents=True)

    handler = runtime.scheduler.get("npm", "cert-watch")
    assert (await handler())["notified"] == 2
    assert (await handler())["notified"] == 0
    assert path.is_dir()
    assert len(await _cert_notifications(db_session)) == 2


@pytest.mark.asyncio
async def test_cert_watch_retries_after_failed_commit_preparation(client, db_session, test_settings, monkeypatch):
    headers, _ = await _enable(client, db_session, test_settings)
    await _configure(client, headers)
    loaded = get_extension_runtime().loaded["npm"]
    certwatch = sys.modules["nodvard_deck_ext_npm.certwatch"]
    service_class = type(loaded.instance._service)
    now = datetime.now(UTC)
    prepare_delivery = notifications_service.prepare_delivery

    async def fail_second(session, **kwargs):
        prepared = await prepare_delivery(session, **kwargs)
        if prepared.row.correlation_id == "network-cert:12":
            raise RuntimeError("Speichern fehlgeschlagen")
        return prepared

    with monkeypatch.context() as patch:
        patch.setattr(notifications_service, "prepare_delivery", fail_second)
        with pytest.raises(RuntimeError, match="Speichern fehlgeschlagen"):
            await certwatch.run_cert_watch(loaded.ctx, loaded.instance._service, now=now)

    assert await _cert_notifications(db_session) == [("critical", "Zertifikat abgelaufen: Altes Zertifikat")]

    result = await certwatch.run_cert_watch(loaded.ctx, service_class(loaded.ctx), now=now)
    assert result["notified"] == 1
    assert sorted(await _cert_notifications(db_session)) == [
        ("critical", "Zertifikat abgelaufen: Altes Zertifikat"),
        ("warning", "Zertifikat läuft bald ab: nas.home.example"),
    ]


@pytest.mark.asyncio
async def test_cert_watch_respects_legacy_marker_on_update(client, db_session, test_settings):
    headers, _ = await _enable(client, db_session, test_settings)
    await _configure(client, headers)
    loaded = get_extension_runtime().loaded["npm"]
    certwatch = sys.modules["nodvard_deck_ext_npm.certwatch"]
    now = datetime.now(UTC)
    path = Path(str(loaded.ctx.data_dir)) / certwatch.STATE_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    previous = json.dumps({"13": now.date().isoformat()})
    path.write_text(previous, encoding="utf-8")

    service = loaded.instance._service
    assert (await certwatch.run_cert_watch(loaded.ctx, service, now=now))["notified"] == 1
    assert (await certwatch.run_cert_watch(loaded.ctx, service, now=now))["notified"] == 0
    assert await _cert_notifications(db_session) == [("warning", "Zertifikat läuft bald ab: nas.home.example")]
    assert path.read_text(encoding="utf-8") == previous
    assert (await certwatch.run_cert_watch(loaded.ctx, service, now=now + timedelta(days=1)))["notified"] == 2


@pytest.mark.parametrize("old_certificate_present", [False, True])
async def test_cert_watch_scopes_legacy_markers_to_the_first_instance(
    client, db_session, test_settings, old_certificate_present,
):
    headers, fake = await _enable(client, db_session, test_settings)
    await _configure(client, headers)
    old_certificate = fake.certs[-1]
    if not old_certificate_present:
        fake.certs.pop()
    loaded = get_extension_runtime().loaded["npm"]
    certwatch = sys.modules["nodvard_deck_ext_npm.certwatch"]
    service_class = type(loaded.instance._service)
    now = datetime.now(UTC)
    path = Path(str(loaded.ctx.data_dir)) / certwatch.STATE_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({str(old_certificate["id"]): now.date().isoformat()}), encoding="utf-8")

    assert (await certwatch.run_cert_watch(loaded.ctx, service_class(loaded.ctx), now=now))["notified"] == 1
    other = FakeServers("other-npm.test")
    other.certs = [dict(old_certificate, nice_name="Zertifikat der neuen Instanz", domain_names=["other.example"])]
    await _mock_npm_http(loaded.ctx.http, other.handler)
    await _configure(client, headers, url="http://other-npm.test:81")

    assert await certwatch.run_cert_watch(loaded.ctx, service_class(loaded.ctx), now=now) == {
        "checked": 1, "notified": 1,
    }
    assert (await certwatch.run_cert_watch(loaded.ctx, service_class(loaded.ctx), now=now))["notified"] == 0
    assert sorted(await _cert_notifications(db_session)) == [
        ("critical", "Zertifikat abgelaufen: Zertifikat der neuen Instanz"),
        ("warning", "Zertifikat läuft bald ab: nas.home.example"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["enabled", "just_disabled", "already_disabled"])
async def test_cert_watch_ignores_legacy_marker_after_address_change(client, db_session, test_settings, state):
    runtime = get_extension_runtime()
    if state == "already_disabled":
        test_settings.extensions_dir = REPO_EXTENSIONS_DIR
        await extensions_service.discover_and_sync(db_session, test_settings)
        record = await db_session.get(ExtensionRecord, "npm")
        assert record.state == "disabled"
        record.settings = {"url": NPM_URL, "identity": "admin@home.example"}
        await db_session.commit()
        headers = await _login(client)
        fake = FakeServers()
        data_dir = test_settings.ext_data_dir / "npm"
        assert "npm" not in runtime.loaded
    else:
        headers, fake = await _enable(client, db_session, test_settings)
        await _configure(client, headers)
        data_dir = Path(str(runtime.loaded["npm"].ctx.data_dir))
    now = datetime.now(UTC)
    path = data_dir / "cert-notified.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"13": now.date().isoformat()}), encoding="utf-8")
    other = FakeServers("other-npm.test")
    other.certs = [dict(fake.certs[-1], nice_name="Zertifikat der neuen Instanz")]
    if state == "just_disabled":
        res = await client.post("/api/v1/extensions/npm/disable", headers=headers)
        assert res.status_code == 200, res.text
    if state != "enabled":
        res = await client.put("/api/v1/extensions/npm/settings", headers=headers, json={
            "current_password": "correct-horse-battery", "values": {"url": "http://other-npm.test:81"},
        })
        assert res.status_code == 200, res.text
        res = await enable_module(client, "/api/v1/extensions/npm/enable", headers=headers)
        assert res.status_code == 200, res.text
    await _mock_npm_http(runtime.loaded["npm"].ctx.http, other.handler)
    await _configure(client, headers, url="http://other-npm.test:81")

    result = await get_extension_runtime().scheduler.get("npm", "cert-watch")()

    assert result == {"checked": 1, "notified": 1}
    assert await _cert_notifications(db_session) == [("critical", "Zertifikat abgelaufen: Zertifikat der neuen Instanz")]


@pytest.mark.asyncio
@pytest.mark.parametrize("suffix", ["/", "/api/", "/nginx/proxy?tab=1"])
async def test_disabled_npm_keeps_legacy_markers_at_the_same_address(client, db_session, test_settings, suffix):
    test_settings.extensions_dir = REPO_EXTENSIONS_DIR
    await extensions_service.discover_and_sync(db_session, test_settings)
    record = await db_session.get(ExtensionRecord, "npm")
    assert record.state == "disabled"
    record.settings = {"url": NPM_URL, "identity": "admin@home.example"}
    await db_session.commit()
    headers = await _login(client)
    fake = FakeServers()
    path = test_settings.ext_data_dir / "npm" / "cert-notified.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"13": datetime.now(UTC).date().isoformat()}), encoding="utf-8")

    url = NPM_URL + suffix
    saved = await client.put("/api/v1/extensions/npm/settings", headers=headers, json={"values": {"url": url}})
    assert saved.status_code == 200, saved.text
    enabled = await enable_module(client, "/api/v1/extensions/npm/enable", headers=headers)
    assert enabled.status_code == 200, enabled.text
    runtime = get_extension_runtime()
    await _mock_npm_http(runtime.loaded["npm"].ctx.http, fake.handler)
    await _configure(client, headers, url=url)

    assert (await runtime.scheduler.get("npm", "cert-watch")())["notified"] == 1
    assert await _cert_notifications(db_session) == [("warning", "Zertifikat läuft bald ab: nas.home.example")]


@pytest.mark.asyncio
async def test_cert_watch_serializes_parallel_runs(client, db_session, test_settings, monkeypatch):
    headers, _ = await _enable(client, db_session, test_settings)
    await _configure(client, headers)
    loaded = get_extension_runtime().loaded["npm"]
    certwatch = sys.modules["nodvard_deck_ext_npm.certwatch"]
    service = loaded.instance._service
    now = datetime.now(UTC)
    get_settings = loaded.ctx.settings.get
    original_send = loaded.ctx.notify.send_once_per_day
    first_sending, second_started, second_checking = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def settings():
        if asyncio.current_task() is second:
            second_checking.set()
        return await get_settings()

    async def send(notification, **kwargs):
        if asyncio.current_task() is first:
            first_sending.set()
            await second_started.wait()
            assert not second_checking.is_set()
        return await original_send(notification, **kwargs)

    async def run_second():
        await first_sending.wait()
        second_started.set()
        return await certwatch.run_cert_watch(loaded.ctx, service, now=now)

    monkeypatch.setattr(loaded.ctx.settings, "get", settings)
    monkeypatch.setattr(loaded.ctx.notify, "send_once_per_day", send)
    first = asyncio.create_task(certwatch.run_cert_watch(loaded.ctx, service, now=now))
    second = asyncio.create_task(run_second())
    results = await asyncio.wait_for(asyncio.gather(first, second), timeout=5)

    assert second_checking.is_set()
    assert results == [{"checked": 3, "notified": 2}, {"checked": 3, "notified": 0}]
    assert sorted(await _cert_notifications(db_session)) == [
        ("critical", "Zertifikat abgelaufen: Altes Zertifikat"),
        ("warning", "Zertifikat läuft bald ab: nas.home.example"),
    ]


@pytest.mark.asyncio
async def test_cert_watch_notifies_without_proxy_hosts(client, db_session, test_settings):
    headers, fake = await _enable(client, db_session, test_settings)
    await _configure(client, headers)
    fake.certs = [fake.certs[1]]
    original = fake._npm

    def proxy_hosts_down(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/nginx/proxy-hosts":
            return httpx.Response(503)
        return original(request)

    fake._npm = proxy_hosts_down
    handler = get_extension_runtime().scheduler.get("npm", "cert-watch")

    assert await handler() == {"checked": 1, "notified": 1}
    assert await _cert_notifications(db_session) == [("warning", "Zertifikat läuft bald ab: nas.home.example")]
    assert [r.url.path for r in fake.requests] == ["/api/tokens", "/api/nginx/certificates"]


@pytest.mark.asyncio
async def test_cert_watch_logs_certificate_failure_without_old_notifications(client, db_session, test_settings, caplog):
    headers, fake = await _enable(client, db_session, test_settings)
    await _configure(client, headers)
    fake.certs = [fake.certs[1]]
    summary = (await client.get("/api/v1/ext/npm/summary", headers=headers)).json()
    assert summary["state"] == "ok" and summary["certificates"][0]["status"] == "warn"
    fake.requests.clear()
    original = fake._npm

    def certificates_down(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/nginx/certificates":
            return httpx.Response(503)
        return original(request)

    fake._npm = certificates_down
    handler = get_extension_runtime().scheduler.get("npm", "cert-watch")
    with caplog.at_level(logging.WARNING, logger="nodvard_deck.ext.npm"):
        result = await handler()

    reason = (
        "Nginx Proxy Manager startet gerade noch oder ist kurz nicht bereit. "
        "Bitte in einer Minute erneut versuchen."
    )
    assert result == {"checked": 0, "notified": 0, "skipped": reason}
    assert f"Zertifikatsprüfung übersprungen: {reason}" in caplog.text
    assert await _cert_notifications(db_session) == []
    assert [r.url.path for r in fake.requests] == ["/api/nginx/certificates"]


@pytest.mark.asyncio
async def test_cert_watch_is_quiet_when_not_configured(client, db_session, test_settings):
    await _enable(client, db_session, test_settings)
    handler = get_extension_runtime().scheduler.get("npm", "cert-watch")
    assert (await handler())["notified"] == 0
    assert await _cert_notifications(db_session) == []


# Stand vor dem Update (0.8): Der Nginx Proxy Manager steckt im Modul „Netzwerk“, das beim Einschalten diese Rechte bekam.
OLD_NETWORK_GRANTED = [
    "net.outbound", "net.outbound.insecure_tls", "hosts.execute", "secrets.read:network-*", "schedule.register",
    "notify.send",
]
OLD_NETWORK = {"npm": {"url": NPM_URL, "identity": "admin@home.example", "notify_expiring": True}}


async def _installation_before(db_session, test_settings, *, state: str = "enabled", settings: dict | None = None) -> str:
    from nodvard_deck.core import vault
    from nodvard_deck.models import DashboardLayout

    db_session.add(ExtensionRecord(
        id="network", version="0.1.0", api_version="0.1.0", state=state, source="bundled",
        settings=OLD_NETWORK if settings is None else settings, manifest={"id": "network", "name": "Netzwerk"},
        granted_permissions=OLD_NETWORK_GRANTED,
    ))
    db_session.add(DashboardLayout(user_id="u1", name="Standard", is_default=True, items=[
        {"ext_id": "network", "widget_id": "certificates", "x": 2, "y": 0, "w": 2, "h": 2, "config": {}},
    ]))
    await vault.create_secret(
        db_session, vault.load_keyring(test_settings), label="network-npm-password", kind="generic",
        plaintext=NPM_PASSWORD, owner_ext_id="network",
    )
    proposal = Action(
        ext_id="network", action_type="network.npm_host_disable", payload={"host_id": 2}, risk="medium", status="proposed",
        proposed_by_type="user", proposed_by_id="x", reason="Vor dem Update vorgeschlagen",
    )
    db_session.add(proposal)
    await db_session.commit()
    return proposal.id


async def _boot(db_session, test_settings) -> None:
    from nodvard_deck.main import app

    test_settings.extensions_dir = REPO_EXTENSIONS_DIR
    await extensions_service.discover_and_sync(db_session, test_settings)
    await extensions_service.load_enabled_from_registry(app, db_session, test_settings)
    await db_session.commit()


@pytest.mark.asyncio
async def test_update_moves_npm_out_of_network(client, db_session, test_settings):
    from nodvard_deck.models import DashboardLayout, Secret

    proposal_id = await _installation_before(db_session, test_settings)
    await _boot(db_session, test_settings)
    db_session.expire_all()

    npm = await db_session.get(ExtensionRecord, "npm")
    assert npm.state == "enabled", npm.last_error
    assert npm.settings == OLD_NETWORK["npm"]
    assert (await db_session.get(ExtensionRecord, "network")).settings == OLD_NETWORK, "die alte Zeile bleibt für den Rückweg"
    layout = (await db_session.execute(select(DashboardLayout))).scalar_one()
    assert [(i["ext_id"], i["widget_id"], i["x"]) for i in layout.items] == [("npm", "certificates", 2)]
    secret = (await db_session.execute(select(Secret).where(Secret.label == "network-npm-password"))).scalar_one()
    assert secret.owner_ext_id == "npm"
    adopted = (await db_session.execute(
        select(AuditEntry).where(AuditEntry.action == "extension.adopted", AuditEntry.target_id == "npm")
    )).scalar_one()
    assert adopted.detail == {
        "from": "network", "settings": True, "enabled": True, "widgets": 1, "secrets": 1, "extra_permissions": [],
    }
    runtime = get_extension_runtime()
    assert {"npm", "network"} <= set(runtime.loaded), "„Netzwerk“ bleibt als Wegweiser geladen"
    assert runtime.scheduler.get("npm", "cert-watch") is not None

    fake = FakeServers()
    await _mock_npm_http(runtime.loaded["npm"].ctx.http, fake.handler)
    headers = await _login(client)
    body = (await client.get("/api/v1/ext/npm/summary", headers=headers)).json()
    assert body["state"] == "ok", body
    assert (await client.get("/api/v1/ext/network/npm", headers=headers)).json() == body
    certs = (await client.get("/api/v1/ext/network/widgets/certificates", headers=headers)).json()
    assert certs == (await client.get("/api/v1/ext/npm/widgets/certificates", headers=headers)).json()
    assert (await client.get("/api/v1/ext/network/npm/address-check", headers=headers)).status_code == 200
    assert (await client.post("/api/v1/ext/network/npm/hosts/0/enable", headers=headers)).status_code == 422
    pages = {p["ext_id"]: p for p in (await client.get("/api/v1/pages", headers=headers)).json()}
    assert (pages["npm"]["component"], pages["network"]["component"]) == ("NpmPage", "NetworkPage")

    approved = await _approve(client, headers, proposal_id)
    assert (approved["status"], approved["action_type"]) == ("succeeded", "network.npm_host_disable")
    assert fake.npm_calls == ["disable 2"]
    shell = runtime.loaded["network"]
    assert (await shell.instance.health(shell.ctx)).healthy is True


@pytest.mark.asyncio
@pytest.mark.parametrize(("state", "settings"), [
    ("enabled", {"pihole": {"url": "http://pihole.test"}}),
    ("disabled", OLD_NETWORK),
    ("enabled", {"npm": {"url": "", "identity": "", "notify_expiring": True}}),
])
async def test_npm_only_starts_where_it_was_in_use(client, db_session, test_settings, state, settings):
    await _installation_before(db_session, test_settings, state=state, settings=settings)
    await _boot(db_session, test_settings)
    db_session.expire_all()
    assert (await db_session.get(ExtensionRecord, "npm")).state == "disabled"
    assert "npm" not in get_extension_runtime().loaded


DUMMY_USER = "deck-leser"
DUMMY_PASSWORD = "dummy-zugang-789"


async def _viewer(client, headers) -> dict:
    roles = {r["name"]: r["id"] for r in (await client.get("/api/v1/roles", headers=headers)).json()}
    created = await client.post(
        "/api/v1/users", json={"username": "gast", "password": "gast-passwort-1", "role_ids": [roles["viewer"]]}, headers=headers,
    )
    assert created.status_code == 201, created.text
    login = await client.post("/api/v1/auth/login", json={"username": "gast", "password": "gast-passwort-1"})
    return {"Authorization": f"Bearer {login.json()['access_token']}"}


async def _reader_texts(client, headers, viewer) -> str:
    texts = []
    for path in ("summary", "address-check", "widgets/certificates"):
        res = await client.get(f"/api/v1/ext/npm/{path}", headers=viewer)
        assert res.status_code == 200, res.text
        texts.append(res.text)
    texts.append((await client.get("/api/v1/apps/suggestions", headers=headers)).text)
    loaded = get_extension_runtime().loaded["npm"]
    texts.append((await loaded.instance.health(loaded.ctx)).message or "")
    return "\n".join(texts)


@pytest.mark.asyncio
@pytest.mark.parametrize(("login_error", "message"), [
    ({"error": {"message": "upstream-only-diagnostic"}},
     "Anmeldung beim Nginx Proxy Manager fehlgeschlagen (HTTP 500)."),
    ({"error": "upstream-only-diagnostic"}, "Anmeldung beim Nginx Proxy Manager fehlgeschlagen (HTTP 500)."),
    (None, "Nginx Proxy Manager meldet einen Fehler (HTTP 500)."),
])
async def test_npmplus_summary_shows_only_a_local_error_message(client, db_session, test_settings, login_error, message):
    headers, _ = await _enable(client, db_session, test_settings)
    await _configure(client, headers, url="https://npm.test:81", login_type="npmplus")
    viewer = await _viewer(client, headers)

    def npmplus(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/tokens":
            if login_error is not None:
                return httpx.Response(500, json=login_error)
            return httpx.Response(200, json={}, headers={
                "Set-Cookie": "__Host-Http-token=test-session; Path=/; Secure; HttpOnly",
            })
        assert request.url.path == "/api/nginx/certificates"
        assert request.headers.get("Cookie") == "__Host-Http-token=test-session"
        return httpx.Response(500, json={"error": {"message": "upstream-only-diagnostic"}})

    loaded = get_extension_runtime().loaded["npm"]
    await _mock_npm_http(loaded.ctx.http, npmplus)
    response = await client.get("/api/v1/ext/npm/summary", headers=viewer)

    assert response.status_code == 200
    assert response.json()["state"] == "unreachable"
    assert response.json()["message"] == message
    assert "upstream-only-diagnostic" not in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("url", [
    f"http://{DUMMY_USER}:{DUMMY_PASSWORD}@npm.test:81/nginx/proxy",
    f"{DUMMY_USER}:{DUMMY_PASSWORD}@npm.test:81",
    f"https://{DUMMY_PASSWORD}@npm.test",
])
async def test_address_with_credentials_is_refused_when_saving(client, db_session, test_settings, url):
    headers, fake = await _enable(client, db_session, test_settings)
    res = await client.put(
        "/api/v1/extensions/npm/settings",
        json={"current_password": "correct-horse-battery", "values": {"url": url, "identity": "admin@home.example"}}, headers=headers,
    )
    assert res.status_code == 422, res.text
    assert "Benutzername oder Passwort" in res.json()["detail"]
    assert DUMMY_PASSWORD not in res.text and DUMMY_USER not in res.text
    stored = (await client.get("/api/v1/extensions/npm/settings", headers=headers)).json()
    assert DUMMY_PASSWORD not in json.dumps(stored)
    assert fake.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize("url", ["http://npm.test:81/nginx/proxy", "192.0.2.21:81", "https://[2001:db8::21]:81/npm"])
async def test_normal_addresses_are_still_accepted(client, db_session, test_settings, url):
    headers, _ = await _enable(client, db_session, test_settings)
    res = await client.put(
        "/api/v1/extensions/npm/settings",
        json={"current_password": "correct-horse-battery", "values": {"url": url, "identity": "admin@home.example"}}, headers=headers,
    )
    assert res.status_code == 200, res.text


@pytest.mark.asyncio
async def test_stored_address_with_credentials_never_reaches_readers(client, db_session, test_settings):
    headers, fake = await _enable(client, db_session, test_settings)
    await _configure(client, headers)
    loaded = get_extension_runtime().loaded["npm"]
    await loaded.ctx.settings.set({"url": f"http://{DUMMY_USER}:{DUMMY_PASSWORD}@npm.test:81/nginx/proxy", "identity": "admin@home.example"})
    viewer = await _viewer(client, headers)

    # httpx macht aus `benutzer:passwort@` eine Basic-Anmeldung, die das Token ersetzt; der Nachbau lehnt das ab.
    summary = (await client.get("/api/v1/ext/npm/summary", headers=viewer)).json()
    assert summary["state"] == "auth_failed" and summary["url"] == NPM_URL, summary
    text = await _reader_texts(client, headers, viewer)
    assert DUMMY_PASSWORD not in text and DUMMY_USER not in text

    # Die Verbindung selbst nutzt die gespeicherte Adresse weiter.
    assert fake.requests and all(r.url.host == "npm.test" for r in fake.requests)

    checked = fake._npm

    def any_token(request: httpx.Request) -> httpx.Response:
        if request.url.path != "/api/tokens" and fake.npm_tokens:
            request.headers["Authorization"] = f"Bearer {next(iter(fake.npm_tokens))}"
        return checked(request)

    fake._npm = any_token
    summary = (await client.get("/api/v1/ext/npm/summary", headers=viewer)).json()
    assert summary["state"] == "ok" and summary["url"] == NPM_URL, summary
    text = await _reader_texts(client, headers, viewer)
    assert DUMMY_PASSWORD not in text and DUMMY_USER not in text

    fake.down.add("npm.test")
    summary = (await client.get("/api/v1/ext/npm/summary", headers=viewer)).json()
    assert summary["state"] == "unreachable" and summary["url"] == NPM_URL, summary
    text = await _reader_texts(client, headers, viewer)
    assert DUMMY_PASSWORD not in text and DUMMY_USER not in text


@pytest.mark.asyncio
async def test_summary_uses_one_settings_snapshot_for_client_and_url(client, db_session, test_settings, monkeypatch):
    headers, _ = await _enable(client, db_session, test_settings)
    await _configure(client, headers)
    loaded = get_extension_runtime().loaded["npm"]
    settings = loaded.ctx.settings
    old_url = f"http://{DUMMY_USER}:{DUMMY_PASSWORD}@npm.test:81/nginx/proxy"
    await settings.set({"url": old_url, "identity": "admin@home.example"})
    original_get = settings.get
    changed = False

    async def get_and_change() -> dict:
        nonlocal changed
        values = await original_get()
        if not changed:
            changed = True
            await settings.set({"url": "http://new-npm.test:81", "identity": "admin@home.example"})
        return values

    monkeypatch.setattr(settings, "get", get_and_change)
    summary = (await client.get("/api/v1/ext/npm/summary", headers=headers)).json()

    assert changed and (await original_get())["url"] == "http://new-npm.test:81"
    assert summary["url"] == NPM_URL
    assert DUMMY_PASSWORD not in json.dumps(summary) and DUMMY_USER not in json.dumps(summary)


@pytest.mark.asyncio
@pytest.mark.parametrize("pause_at", ["settings", "client"])
async def test_paused_summary_skips_login_after_address_change(client, db_session, test_settings, monkeypatch, pause_at):
    headers, fake = await _enable(client, db_session, test_settings)
    await _configure(client, headers)
    loaded = get_extension_runtime().loaded["npm"]
    service = loaded.instance._service
    paused, resume = asyncio.Event(), asyncio.Event()

    async def pause_once():
        if not paused.is_set():
            paused.set()
            await resume.wait()

    if pause_at == "settings":
        original = loaded.ctx.settings.get

        async def get_settings():
            values = await original()
            await pause_once()
            return values

        monkeypatch.setattr(loaded.ctx.settings, "get", get_settings)
    else:
        original_client = service.npm_client

        async def get_client(settings=None):
            npm = await original_client(settings)
            await pause_once()
            return npm

        monkeypatch.setattr(service, "npm_client", get_client)

    summary = asyncio.create_task(client.get("/api/v1/ext/npm/summary", headers=headers))
    try:
        await asyncio.wait_for(paused.wait(), timeout=5)
        saved = await client.put(
            "/api/v1/extensions/npm/settings", headers=headers,
            json={"current_password": "correct-horse-battery", "values": {"url": "http://new-npm.test:81"}},
        )
        assert saved.status_code == 200
        password = "anderes-testpasswort"
        saved = await client.put(
            "/api/v1/extensions/npm/secrets", headers=headers,
            json={"label": "network-npm-password", "value": password},
        )
        assert saved.status_code == 204
    finally:
        resume.set()
        result = await summary

    assert fake.requests == []
    assert result.status_code == 200 and result.json()["state"] != "ok"

    def new_npm(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "new-npm.test"
        if request.url.path == "/api/tokens":
            if _body(request).get("secret") == password:
                return httpx.Response(200, json={"token": "jwt-test"})
            return httpx.Response(401)
        assert request.headers.get("Authorization") == "Bearer jwt-test"
        return httpx.Response(200, json=[])

    await _mock_npm_http(loaded.ctx.http, new_npm)
    result = await client.get("/api/v1/ext/npm/summary", headers=headers)
    assert result.status_code == 200 and result.json()["state"] == "ok"


@pytest.mark.asyncio
async def test_unusable_stored_address_is_not_quoted_with_credentials(client, db_session, test_settings):
    headers, fake = await _enable(client, db_session, test_settings)
    loaded = get_extension_runtime().loaded["npm"]
    viewer = await _viewer(client, headers)
    for url in (f"ftp://{DUMMY_USER}:{DUMMY_PASSWORD}@npm.test", f"http://{DUMMY_USER}:{DUMMY_PASSWORD}@"):
        await loaded.ctx.settings.set({"url": url, "identity": "admin@home.example"})
        summary = (await client.get("/api/v1/ext/npm/summary", headers=viewer)).json()
        assert summary["invalid"] is True and "ist ungültig" in summary["message"], summary
        text = await _reader_texts(client, headers, viewer)
        assert DUMMY_PASSWORD not in text and DUMMY_USER not in text, url
    await loaded.ctx.settings.set({"url": "ftp://npm.test", "identity": "admin@home.example"})
    summary = (await client.get("/api/v1/ext/npm/summary", headers=viewer)).json()
    assert "„ftp://npm.test“" in summary["message"]
    assert fake.requests == []


@pytest.mark.asyncio
async def test_parser_error_does_not_expose_stored_npm_address(client, db_session, test_settings):
    headers, _ = await _enable(client, db_session, test_settings)
    loaded = get_extension_runtime().loaded["npm"]
    await loaded.ctx.settings.set({
        "url": "http://[" + DUMMY_USER + ":dummy-zugang]#rest@npm.test",
        "identity": "admin@home.example",
    })
    viewer = await _viewer(client, headers)

    summary = await client.get("/api/v1/ext/npm/summary", headers=viewer)
    tile = await client.get("/api/v1/ext/npm/widgets/certificates", headers=viewer)

    assert summary.json()["invalid"] is True
    assert all(part not in summary.text for part in ("deck-leser", "dummy-zugang", "rest", "npm.test"))
    assert all(part not in tile.text for part in ("deck-leser", "dummy-zugang", "rest", "npm.test"))


TRICKY_PASSWORDS = ["teil-eins/teil-zwei", "teil-eins#teil-zwei", "teil-eins?teil-zwei", "teil-eins@teil-zwei"]


@pytest.mark.asyncio
@pytest.mark.parametrize("password", TRICKY_PASSWORDS)
async def test_password_with_url_characters_is_refused_when_saving(client, db_session, test_settings, password):
    headers, fake = await _enable(client, db_session, test_settings)
    url = f"http://{DUMMY_USER}:{password}@npm.test:81"
    res = await client.put(
        "/api/v1/extensions/npm/settings", json={"current_password": "correct-horse-battery", "values": {"url": url, "identity": "admin@home.example"}}, headers=headers,
    )
    assert res.status_code == 422, res.text
    assert "teil-eins" not in res.text and "teil-zwei" not in res.text
    assert fake.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize("password", TRICKY_PASSWORDS)
async def test_stored_password_with_url_characters_never_reaches_readers(client, db_session, test_settings, password):
    headers, _ = await _enable(client, db_session, test_settings)
    await _configure(client, headers)
    loaded = get_extension_runtime().loaded["npm"]
    await loaded.ctx.settings.set({"url": f"http://{DUMMY_USER}:{password}@npm.test:81", "identity": "admin@home.example"})
    viewer = await _viewer(client, headers)
    text = await _reader_texts(client, headers, viewer)
    assert "teil-eins" not in text and "teil-zwei" not in text and DUMMY_USER not in text


WIDE_AT_SIGNS = [chr(0xFF20), chr(0xFE6B)]


@pytest.mark.asyncio
@pytest.mark.parametrize("at", WIDE_AT_SIGNS)
async def test_wide_at_sign_is_refused_when_saving(client, db_session, test_settings, at):
    headers, fake = await _enable(client, db_session, test_settings)
    url = f"http://{DUMMY_USER}:teil-eins{at}npm.test:81"
    res = await client.put(
        "/api/v1/extensions/npm/settings", json={"current_password": "correct-horse-battery", "values": {"url": url, "identity": "admin@home.example"}}, headers=headers,
    )
    assert res.status_code == 422, res.text
    assert "teil-eins" not in res.text and DUMMY_USER not in res.text
    assert fake.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize("at", WIDE_AT_SIGNS)
@pytest.mark.parametrize("password", ["teil-eins", "teil-eins/teil-zwei"])
async def test_stored_wide_at_sign_never_reaches_readers(client, db_session, test_settings, at, password):
    headers, _ = await _enable(client, db_session, test_settings)
    await _configure(client, headers)
    loaded = get_extension_runtime().loaded["npm"]
    await loaded.ctx.settings.set({"url": f"http://{DUMMY_USER}:{password}{at}npm.test:81", "identity": "admin@home.example"})
    viewer = await _viewer(client, headers)
    text = await _reader_texts(client, headers, viewer)
    assert "teil-eins" not in text and "teil-zwei" not in text and DUMMY_USER not in text
