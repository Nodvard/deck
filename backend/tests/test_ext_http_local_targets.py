import asyncio
import socket
import sys
from pathlib import Path
from typing import Self

import httpx
import pytest
from nodvard_sdk import load_manifest
from nodvard_sdk.errors import PermissionDenied

from nodvard_deck.ext import context
from nodvard_deck.ext.context import HttpHandle, OutboundLocalDenied, _PermissionChecker

pytestmark = pytest.mark.loopback_guard


@pytest.fixture(autouse=True)
def _fresh_log_throttle():
    context._local_denied_logged.clear()
    yield
    context._local_denied_logged.clear()

REPO = Path(__file__).resolve().parents[2]
PIN = "AA:" * 31 + "AA"


def _handle(*perms: str) -> HttpHandle:
    granted = list(perms)
    return HttpHandle(_PermissionChecker("ext-1", granted), granted)


class _Server:
    """Zählt Verbindungen und antwortet mit 200, damit sichtbar ist, ob überhaupt etwas ankam."""

    def __init__(self) -> None:
        self.connections = 0

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.connections += 1
        try:
            await reader.readuntil(b"\r\n\r\n")
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
            await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()

    async def __aenter__(self) -> Self:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc: object) -> None:
        self._server.close()
        await self._server.wait_closed()


@pytest.fixture
async def server():
    async with _Server() as srv:
        yield srv


@pytest.fixture
def resolve_to(monkeypatch):
    def install(mapping: dict[str, list[str]]) -> None:
        real = socket.getaddrinfo

        def fake(host, port, *args, **kwargs):
            if host in mapping:
                out = []
                for address in mapping[host]:
                    family = socket.AF_INET6 if ":" in address else socket.AF_INET
                    sockaddr = (address, port, 0, 0) if family == socket.AF_INET6 else (address, port)
                    out.append((family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", sockaddr))
                return out
            return real(host, port, *args, **kwargs)

        monkeypatch.setattr(socket, "getaddrinfo", fake)

    return install


# Zahl-, Hex- und Kurzschreibweisen sowie Zonen kennt nur der Namensdienst von Linux und macOS.
POSIX_ONLY = pytest.mark.skipif(sys.platform == "win32", reason="Schreibweise kennt der Namensdienst von Windows nicht")


@pytest.mark.parametrize(
    "host",
    [
        "127.0.0.1",
        "localhost",
        pytest.param("2130706433", marks=POSIX_ONLY),
        pytest.param("0x7f000001", marks=POSIX_ONLY),
        pytest.param("127.1", marks=POSIX_ONLY),
        "0.0.0.0",
    ],
)
async def test_free_outbound_does_not_reach_deck_itself(server, host):
    handle = _handle("net.outbound")
    try:
        with pytest.raises(OutboundLocalDenied):
            await handle.get(f"http://{host}:{server.port}/")
    finally:
        await handle.aclose()
    assert server.connections == 0


@pytest.mark.parametrize(
    "url",
    [
        "http://[::1]:8080/",
        "http://[::ffff:127.0.0.1]:8080/",
        "http://[::]:8080/",
        "http://169.254.169.254/latest/meta-data/",
        "http://[::ffff:169.254.169.254]/",
    ],
)
async def test_free_outbound_refuses_every_local_class(url):
    handle = _handle("net.outbound")
    try:
        with pytest.raises(OutboundLocalDenied):
            await handle.get(url)
    finally:
        await handle.aclose()


async def test_the_check_runs_on_the_resolved_address(server, resolve_to):
    resolve_to({"metadata.example": ["169.254.169.254"], "deck.example": ["127.0.0.1"]})
    handle = _handle("net.outbound")
    try:
        with pytest.raises(OutboundLocalDenied):
            await handle.get("http://metadata.example/")
        with pytest.raises(OutboundLocalDenied):
            await handle.get(f"http://deck.example:{server.port}/")
    finally:
        await handle.aclose()
    assert server.connections == 0


async def test_the_connection_goes_to_the_checked_address(server, resolve_to):
    # Ein zweites Auflösen beim Verbinden (DNS-Rebinding) gibt es nicht: verbunden wird mit der geprüften Adresse.
    resolve_to({"twice.example": ["169.254.169.254", "127.0.0.1"]})
    handle = _handle("net.outbound", "net.outbound:127.0.0.1")
    seen: list[str] = []
    real = context._CheckedBackend.connect_tcp

    async def spy(self, host, port, **kwargs):
        stream = await real(self, host, port, **kwargs)
        seen.append(stream.get_extra_info("server_addr")[0])
        return stream

    try:
        context._CheckedBackend.connect_tcp = spy
        response = await handle.get(f"http://twice.example:{server.port}/")
    finally:
        context._CheckedBackend.connect_tcp = real
        await handle.aclose()
    assert response.status_code == 200
    assert seen == ["127.0.0.1"]


async def test_an_explicit_entry_allows_the_local_address(server):
    handle = _handle("net.outbound", "net.outbound:127.0.0.1")
    try:
        for host in ("127.0.0.1", "localhost"):
            response = await handle.get(f"http://{host}:{server.port}/")
            assert response.status_code == 200
    finally:
        await handle.aclose()
    assert server.connections == 2


async def test_an_entry_for_a_range_inside_the_local_network_counts(server):
    handle = _handle("net.outbound:127.0.0.0/8")
    try:
        response = await handle.get(f"http://127.0.0.1:{server.port}/")
    finally:
        await handle.aclose()
    assert response.status_code == 200


@pytest.mark.parametrize("cidr", ["0.0.0.0/0", "127.0.0.2/32", "169.254.0.0/16"])
async def test_a_range_that_does_not_name_the_address_does_not_count(server, cidr):
    handle = _handle("net.outbound", f"net.outbound:{cidr}")
    try:
        with pytest.raises(OutboundLocalDenied):
            await handle.get(f"http://127.0.0.1:{server.port}/")
    finally:
        await handle.aclose()
    assert server.connections == 0


@POSIX_ONLY
async def test_link_local_with_a_zone_is_refused():
    handle = _handle("net.outbound")
    try:
        with pytest.raises(OutboundLocalDenied) as caught:
            await handle._checked_addresses("fe80::1%lo", 80)
    finally:
        await handle.aclose()
    assert caught.value.address == "fe80::1"


async def test_an_entry_for_link_local_allows_only_link_local():
    handle = _handle("net.outbound", "net.outbound:169.254.169.254")
    try:
        assert await handle._checked_addresses("169.254.169.254", 80) == ["169.254.169.254"]
        with pytest.raises(OutboundLocalDenied):
            await handle._checked_addresses("169.254.169.253", 80)
        with pytest.raises(OutboundLocalDenied):
            await handle._checked_addresses("127.0.0.1", 80)
    finally:
        await handle.aclose()


async def test_ordinary_addresses_stay_reachable():
    handle = _handle("net.outbound")
    try:
        assert await handle._checked_addresses("192.0.2.10", 443) == ["192.0.2.10"]
        assert await handle._checked_addresses("2001:db8::1", 443) == ["2001:db8::1"]
    finally:
        await handle.aclose()


@pytest.mark.parametrize(
    ("address", "embedded"),
    [
        ("::127.0.0.1", "127.0.0.1"),
        ("::169.254.169.254", "169.254.169.254"),
        ("::0.0.0.2", "0.0.0.2"),
        ("64:ff9b::7f00:1", "127.0.0.1"),
        ("64:ff9b::a9fe:a9fe", "169.254.169.254"),
        ("64:ff9b::1", "0.0.0.1"),
        ("2002:7f00:1::", "127.0.0.1"),
        ("2002:a9fe:a9fe::1", "169.254.169.254"),
        ("2002::1", "0.0.0.0"),
    ],
)
async def test_ipv4_embedded_in_ipv6_is_refused(address, embedded):
    handle = _handle("net.outbound")
    try:
        with pytest.raises(OutboundLocalDenied) as caught:
            await handle._checked_addresses(address, 80)
    finally:
        await handle.aclose()
    assert caught.value.address == embedded


@pytest.mark.parametrize("address", ["64:ff9b::808:808", "2002:c000:20a::1", "::192.0.2.10"])
async def test_ipv4_embedded_in_ipv6_stays_reachable_when_harmless(address):
    handle = _handle("net.outbound")
    try:
        assert await handle._checked_addresses(address, 443) == [address]
    finally:
        await handle.aclose()


async def test_an_entry_for_ipv6_loopback_still_allows_it():
    handle = _handle("net.outbound", "net.outbound:::1/128")
    try:
        assert await handle._checked_addresses("::1", 80) == ["::1"]
        with pytest.raises(OutboundLocalDenied):
            await handle._checked_addresses("::127.0.0.1", 80)
    finally:
        await handle.aclose()


async def test_an_ipv4_entry_allows_the_same_address_embedded_in_ipv6():
    handle = _handle("net.outbound", "net.outbound:127.0.0.1")
    try:
        assert await handle._checked_addresses("64:ff9b::7f00:1", 80) == ["64:ff9b::7f00:1"]
    finally:
        await handle.aclose()


async def test_insecure_and_pinned_clients_are_checked_too(server):
    handle = _handle("net.outbound", "net.outbound.insecure_tls")
    try:
        with pytest.raises(OutboundLocalDenied):
            await handle.get(f"https://127.0.0.1:{server.port}/", insecure_tls=True)
        with pytest.raises(OutboundLocalDenied):
            await handle.get(f"https://127.0.0.1:{server.port}/", pinned_sha256=PIN)
        with pytest.raises(OutboundLocalDenied):
            async with handle.stream("GET", f"http://127.0.0.1:{server.port}/"):
                pass
    finally:
        await handle.aclose()
    assert server.connections == 0


async def test_websocket_is_checked_before_connecting(server):
    handle = _handle("net.outbound")
    try:
        with pytest.raises(OutboundLocalDenied):
            async with handle.websocket(f"ws://127.0.0.1:{server.port}/"):
                pass
    finally:
        await handle.aclose()
    assert server.connections == 0


async def test_websocket_with_an_entry_reaches_the_server(server):
    handle = _handle("net.outbound", "net.outbound:127.0.0.1")
    try:
        with pytest.raises(Exception) as caught:
            async with handle.websocket(f"ws://localhost:{server.port}/", open_timeout_s=5):
                pass
    finally:
        await handle.aclose()
    assert not isinstance(caught.value, PermissionDenied)
    assert server.connections == 1


async def test_peer_certificate_is_checked_before_connecting(server):
    handle = _handle("net.outbound")
    try:
        with pytest.raises(OutboundLocalDenied):
            await handle.peer_certificate(f"https://127.0.0.1:{server.port}/")
    finally:
        await handle.aclose()
    assert server.connections == 0


async def test_a_name_that_does_not_resolve_is_an_ordinary_connect_error(monkeypatch):
    def fail(*args, **kwargs):
        raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")

    monkeypatch.setattr(socket, "getaddrinfo", fail)
    handle = _handle("net.outbound")
    try:
        with pytest.raises(httpx.ConnectError):
            await handle.get("http://nas.example/")
    finally:
        await handle.aclose()


def test_the_message_tells_the_user_what_to_enter():
    text = str(OutboundLocalDenied("pihole", "127.0.0.1"))
    assert "127.0.0.1" in text and "Heimnetz" in text
    assert "net.outbound" not in text
    assert isinstance(OutboundLocalDenied("pihole", "127.0.0.1"), PermissionDenied)


HOME = "Trag die Adresse des Rechners im Heimnetz ein, nicht localhost oder 127.0.0.1"
LINK = "Gib dem Gerät eine feste Adresse im Heimnetz und trag diese ein"
FILTER = "Vermutlich sperrt ein DNS-Filter (etwa Pi-hole) diesen Namen, prüfe dort die Sperrliste"
HOME_OR_DNS = f"{HOME} oder prüfe, ob ein DNS-Filter oder ein hosts-Eintrag den Namen umlenkt"
PLACEHOLDER = "Trag statt der Platzhalter-Adresse die echte Adresse des Rechners ein"


@pytest.mark.parametrize(
    ("address", "host", "advice", "rest"),
    [
        ("127.0.0.1", "nas", HOME_OR_DNS, "'nas' zeigt auf 127.0.0.1, also auf eine Adresse von Deck selbst."),
        ("::1", "nas", HOME_OR_DNS, "'nas' zeigt auf ::1, also auf eine Adresse von Deck selbst."),
        ("127.0.0.1", "localhost", HOME, "'localhost' zeigt auf 127.0.0.1, also auf eine Adresse von Deck selbst."),
        ("::1", "ip6-localhost", HOME, "'ip6-localhost' zeigt auf ::1, also auf eine Adresse von Deck selbst."),
        ("127.0.0.1", "app.localhost", HOME, "'app.localhost' zeigt auf 127.0.0.1, also auf eine Adresse von Deck selbst."),
        (
            "169.254.169.254",
            "meta",
            LINK,
            "'meta' zeigt auf 169.254.169.254, also auf eine Adresse, die nur im eigenen Netzabschnitt erreichbar ist.",
        ),
        ("fe80::1", "nas", LINK, "'nas' zeigt auf fe80::1, also auf eine Adresse, die nur im eigenen Netzabschnitt erreichbar ist."),
        ("127.0.0.1", None, HOME, "127.0.0.1 ist eine Adresse von Deck selbst."),
        ("169.254.1.1", None, LINK, "169.254.1.1 ist eine Adresse, die nur im eigenen Netzabschnitt erreichbar ist."),
        ("0.0.0.0", None, PLACEHOLDER, "0.0.0.0 ist eine Platzhalter-Adresse ohne Ziel im Heimnetz."),
        ("::", "nas", FILTER, "'nas' zeigt auf ::, also auf eine Platzhalter-Adresse ohne Ziel im Heimnetz."),
        ("0.0.0.0", "ads.example", FILTER, "'ads.example' zeigt auf 0.0.0.0, also auf eine Platzhalter-Adresse ohne Ziel im Heimnetz."),
    ],
)
def test_the_message_names_the_kind_of_address(address, host, advice, rest):
    assert str(OutboundLocalDenied("pihole", address, host)) == f"{advice}: {rest}"


async def test_a_name_a_dns_filter_blocked_gets_the_filter_advice(resolve_to):
    resolve_to({"tracker.example": ["0.0.0.0"]})
    handle = _handle("net.outbound")
    try:
        with pytest.raises(OutboundLocalDenied) as caught:
            await handle.get("https://tracker.example/")
    finally:
        await handle.aclose()
    assert str(caught.value).startswith(FILTER)


async def test_a_name_appears_in_the_message_and_the_entry_in_the_log(resolve_to, caplog):
    resolve_to({"nas": ["127.0.1.1"]})
    handle = _handle("net.outbound")
    try:
        with caplog.at_level("WARNING", logger="nodvard_deck.ext"), pytest.raises(OutboundLocalDenied) as caught:
            await handle.get("http://nas/")
    finally:
        await handle.aclose()
    assert "'nas'" in str(caught.value) and "127.0.1.1" in str(caught.value)
    assert any("net.outbound:127.0.1.1" in r.getMessage() and "ext-1" in r.getMessage() for r in caplog.records)


async def test_the_message_shows_ipv4_in_ipv6_as_ipv4():
    handle = _handle("net.outbound")
    try:
        with pytest.raises(OutboundLocalDenied) as caught:
            await handle._checked_addresses("::ffff:127.0.0.1", 80)
    finally:
        await handle.aclose()
    assert caught.value.address == "127.0.0.1"


def test_shield_names_the_local_ai_service_explicitly():
    manifest = load_manifest(REPO / "extensions" / "shield" / "extension.toml")
    local = [p for p in manifest.permissions if p.startswith("net.outbound:")]
    assert sorted(local) == ["net.outbound:127.0.0.1", "net.outbound:::1"]


async def test_shield_reaches_an_ai_service_on_the_same_machine(server):
    manifest = load_manifest(REPO / "extensions" / "shield" / "extension.toml")
    handle = HttpHandle(_PermissionChecker("shield", manifest.permissions), manifest.permissions)
    try:
        response = await handle.get(f"http://localhost:{server.port}/api/tags")
        with pytest.raises(OutboundLocalDenied):
            await handle.get("http://169.254.169.254/")
    finally:
        await handle.aclose()
    assert response.status_code == 200


async def test_the_next_allowed_address_is_tried_when_the_first_refuses(server, resolve_to):
    # 127.0.0.3 lauscht nicht, der Server nur auf 127.0.0.1.
    resolve_to({"dual.example": ["127.0.0.3", "127.0.0.1"]})
    handle = _handle("net.outbound", "net.outbound:127.0.0.0/8")
    try:
        response = await handle.get(f"http://dual.example:{server.port}/")
        assert response.status_code == 200
        with pytest.raises(Exception) as caught:
            async with handle.websocket(f"ws://dual.example:{server.port}/", open_timeout_s=5):
                pass
        assert not isinstance(caught.value, (PermissionDenied, ConnectionRefusedError))
        with pytest.raises(Exception) as caught:
            await handle.peer_certificate(f"https://dual.example:{server.port}/", timeout_s=5)
        assert not isinstance(caught.value, (PermissionDenied, ConnectionRefusedError))
    finally:
        await handle.aclose()
    assert server.connections == 3


async def test_a_slow_lookup_is_a_timeout(monkeypatch):
    import time

    def slow(*args, **kwargs):
        time.sleep(1.5)
        raise socket.gaierror(socket.EAI_AGAIN, "langsam")

    monkeypatch.setattr(socket, "getaddrinfo", slow)
    handle = _handle("net.outbound")
    try:
        with pytest.raises(httpx.ConnectTimeout):
            await handle.get("http://nas.example/", timeout=0.3)
    finally:
        await handle.aclose()


async def test_a_second_lookup_never_decides_where_the_connection_goes(server, monkeypatch):
    # Erst 127.0.0.1 (erlaubt), danach 127.0.0.2: Wer nach der Prüfung neu auflöst, landet woanders.
    real = socket.getaddrinfo
    calls = {"n": 0}

    def rebinding(host, port, *args, **kwargs):
        if host != "rebind.example":
            return real(host, port, *args, **kwargs)
        calls["n"] += 1
        address = "127.0.0.1" if calls["n"] % 2 == 1 else "127.0.0.2"
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (address, port))]

    monkeypatch.setattr(socket, "getaddrinfo", rebinding)
    handle = _handle("net.outbound", "net.outbound:127.0.0.1")
    try:
        response = await handle.get(f"http://rebind.example:{server.port}/")
        assert response.status_code == 200
        calls["n"] = 0
        with pytest.raises(Exception) as caught:
            async with handle.websocket(f"ws://rebind.example:{server.port}/", open_timeout_s=5):
                pass
        assert not isinstance(caught.value, (PermissionDenied, ConnectionRefusedError))
    finally:
        await handle.aclose()
    assert server.connections == 2


def test_a_transport_without_the_inner_hook_fails_loudly(monkeypatch):
    class Bare:
        def __init__(self, **kwargs):
            pass

    monkeypatch.setattr(context.httpx, "AsyncHTTPTransport", Bare)
    with pytest.raises(RuntimeError, match="Prüfung der Zieladresse"):
        _handle("net.outbound")


def test_httpx_and_httpcore_are_limited_to_the_tested_versions():
    import tomllib
    from importlib.metadata import version

    from packaging.requirements import Requirement

    data = tomllib.loads((REPO / "backend" / "pyproject.toml").read_text(encoding="utf-8"))
    reqs = {r.name.lower(): r for r in map(Requirement, data["project"]["dependencies"])}
    assert str(reqs["httpx"].specifier) == "==0.28.1"
    assert str(reqs["httpcore"].specifier) == "==1.0.9"
    assert version("httpx") in reqs["httpx"].specifier
    assert version("httpcore") in reqs["httpcore"].specifier


ADVICE = "Trag die Adresse des Rechners im Heimnetz ein, nicht localhost oder 127.0.0.1"


@pytest.fixture
def jellyfin_transport(monkeypatch):
    import importlib
    import sys

    monkeypatch.syspath_prepend(str(REPO / "extensions" / "jellyfin" / "src"))
    yield importlib.import_module("nodvard_deck_ext_jellyfin.transport")
    for name in [m for m in sys.modules if m.startswith("nodvard_deck_ext_jellyfin")]:
        del sys.modules[name]


def test_the_advice_survives_the_shortening_in_the_modules(jellyfin_transport):
    long_name = "pihole." + "sehr-langer-name." * 12 + "example"
    text = str(OutboundLocalDenied("jellyfin", "127.0.0.1", long_name))
    assert text.startswith(ADVICE)
    assert ADVICE in jellyfin_transport._short(text)
    assert LINK in jellyfin_transport._short(str(OutboundLocalDenied("jellyfin", "169.254.169.254", long_name)))
    assert FILTER in jellyfin_transport._short(str(OutboundLocalDenied("jellyfin", "0.0.0.0", long_name)))


@pytest.fixture
async def silent_address(monkeypatch):
    """127.0.0.3 nimmt nie an: Der Verbindungsaufbau hängt, bis ihn jemand abbricht."""
    from httpcore._backends import auto

    real_backend = auto.AutoBackend.connect_tcp

    async def backend(self, host, port, *args, **kwargs):
        if host == "127.0.0.3":
            await asyncio.sleep(3600)
        return await real_backend(self, host, port, *args, **kwargs)

    monkeypatch.setattr(auto.AutoBackend, "connect_tcp", backend)
    loop = asyncio.get_running_loop()
    real_loop = loop.create_connection

    async def create_connection(factory, *args, **kwargs):
        host = kwargs.get("host", args[0] if args else None)
        if host == "127.0.0.3":
            await asyncio.sleep(3600)
        return await real_loop(factory, *args, **kwargs)

    loop.create_connection = create_connection
    yield
    del loop.create_connection


async def test_a_silent_first_address_leaves_time_for_the_next(server, resolve_to, silent_address):
    resolve_to({"dual.example": ["127.0.0.3", "127.0.0.1"]})
    handle = _handle("net.outbound", "net.outbound:127.0.0.0/8")
    try:
        response = await handle.get(f"http://dual.example:{server.port}/", timeout=4)
        assert response.status_code == 200
        with pytest.raises(Exception) as caught:
            async with handle.websocket(f"ws://dual.example:{server.port}/", open_timeout_s=4):
                pass
        assert not isinstance(caught.value, (PermissionDenied, TimeoutError))
        # Der Testserver spricht kein TLS: Ob die zweite Adresse erreicht wurde, zeigt nur seine Zählung.
        with pytest.raises(Exception) as caught:
            await handle.peer_certificate(f"https://dual.example:{server.port}/", timeout_s=4)
        assert not isinstance(caught.value, PermissionDenied)
    finally:
        await handle.aclose()
    assert server.connections == 3


async def test_only_silent_addresses_end_in_a_connect_timeout(resolve_to, silent_address):
    resolve_to({"dead.example": ["127.0.0.3"]})
    handle = _handle("net.outbound", "net.outbound:127.0.0.0/8")
    try:
        with pytest.raises(httpx.ConnectTimeout):
            await handle.get("http://dead.example:8080/", timeout=1.5)
    finally:
        await handle.aclose()


@pytest.fixture
def ext_import(monkeypatch):
    import importlib
    import sys

    loaded: list[str] = []

    def load(folder: str, module: str):
        monkeypatch.syspath_prepend(str(REPO / "extensions" / folder / "src"))
        loaded.append(module.split(".", 1)[0])
        return importlib.import_module(module)

    yield load
    for prefix in loaded:
        for name in [m for m in sys.modules if m == prefix or m.startswith(prefix + ".")]:
            del sys.modules[name]


async def test_ntfy_passes_the_advice_on_after_an_old_localhost_setting(ext_import):
    from types import SimpleNamespace

    ntfy = ext_import("ntfy", "nodvard_deck_ext_ntfy")
    handle = _handle("net.outbound")
    channel = ntfy._NtfyChannel(SimpleNamespace(http=handle))
    try:
        with pytest.raises(ntfy.NtfyError) as caught:
            await channel._request("POST", "http://localhost:8081/", json={})
    finally:
        await handle.aclose()
    assert str(caught.value).startswith(ADVICE)


def test_ntfy_extra_channels_pass_the_advice_on(ext_import):
    channels = ext_import("ntfy", "nodvard_deck_ext_ntfy.channels")
    kind = next(iter(channels.KIND_LABELS))
    text = channels.transport_text(kind, OutboundLocalDenied("ntfy", "127.0.0.1", "localhost"))
    assert text.startswith(ADVICE)


async def test_nextcloud_passes_the_advice_on(ext_import):
    serverinfo = ext_import("nextcloud", "nodvard_deck_ext_nextcloud.serverinfo")
    connector = ext_import("nextcloud", "nodvard_deck_ext_nextcloud.connector")
    handle = _handle("net.outbound")
    try:
        with pytest.raises(serverinfo.ServerInfoError) as caught:
            await serverinfo.fetch(handle, "http://localhost:8080", token="t")
    finally:
        await handle.aclose()
    assert str(caught.value).startswith(ADVICE)
    exc = OutboundLocalDenied("nextcloud", "127.0.0.1", "localhost")
    assert connector._transport_problem("PROPFIND", "/", "http://localhost/", exc).startswith(ADVICE)


async def test_vaultwarden_passes_the_advice_on(ext_import):
    client = ext_import("vaultwarden", "nodvard_deck_ext_vaultwarden.client")
    handle = _handle("net.outbound")
    try:
        with pytest.raises(Exception) as caught:
            await client.VaultwardenClient(handle, "http://localhost:8222", insecure_tls=False).info()
    finally:
        await handle.aclose()
    assert ADVICE in str(caught.value)


async def test_other_missing_permissions_keep_the_fixed_sentences(ext_import):
    vaultwarden = ext_import("vaultwarden", "nodvard_deck_ext_vaultwarden.client")
    connector = ext_import("nextcloud", "nodvard_deck_ext_nextcloud.connector")
    ntfy = ext_import("ntfy", "nodvard_deck_ext_ntfy")
    from types import SimpleNamespace

    missing = PermissionDenied("x", "net.outbound:nas.test")

    class Refusing:
        async def request(self, *args, **kwargs):
            raise missing

    with pytest.raises(Exception) as caught:
        await vaultwarden.VaultwardenClient(Refusing(), "https://vault.example", insecure_tls=True).info()
    assert "nicht erlaubt" in str(caught.value) and "Permission" not in str(caught.value)
    assert "Permission" not in connector._transport_problem("GET", "/", "https://cloud.example/", missing)
    with pytest.raises(PermissionDenied):
        await ntfy._NtfyChannel(SimpleNamespace(http=Refusing()))._request("POST", "https://ntfy.example/")


def test_websocket_without_the_inner_hook_fails_loudly(monkeypatch):
    import websockets.asyncio.client as ws_client

    class Bare:
        def __init__(self, *args, **kwargs):
            pass

    monkeypatch.setattr(ws_client, "connect", Bare)
    context._websocket_connect_class.cache_clear()
    try:
        with pytest.raises(RuntimeError, match="Prüfung der Zieladresse"):
            _handle("net.outbound").websocket("ws://192.0.2.10/")
    finally:
        monkeypatch.undo()
        context._websocket_connect_class.cache_clear()


def test_websockets_starts_at_the_version_with_the_hook():
    import tomllib
    from importlib.metadata import version

    from packaging.requirements import Requirement

    data = tomllib.loads((REPO / "backend" / "pyproject.toml").read_text(encoding="utf-8"))
    reqs = {r.name.lower(): r for r in map(Requirement, data["project"]["dependencies"])}
    assert "16.0" not in reqs["websockets"].specifier
    assert version("websockets") in reqs["websockets"].specifier


def test_shield_ai_errors_pass_the_advice_on(ext_import):
    ollama = ext_import("shield", "nodvard_deck_ext_shield.ollama")
    openai_compat = ext_import("shield", "nodvard_deck_ext_shield.openai_compat")
    blocked = OutboundLocalDenied("shield", "0.0.0.0")
    assert ollama._unreachable_text(blocked) == str(blocked)
    assert str(openai_compat._network_error(blocked)) == str(blocked)
    for permission in ("net.outbound.insecure_tls", "net.outbound:nas.test"):
        other = PermissionDenied("shield", permission)
        assert "Permission" not in ollama._unreachable_text(other)
        assert "Permission" not in str(openai_compat._network_error(other))


async def test_a_wrong_certificate_is_not_hidden_by_the_next_address(tmp_path, resolve_to):
    import datetime
    import ssl

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    from nodvard_sdk.errors import CertificateMismatch

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "pve.example")])
    now = datetime.datetime.now(datetime.UTC)
    cert = (
        x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5)).not_valid_after(now + datetime.timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    (tmp_path / "c.pem").write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    (tmp_path / "k.pem").write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(tmp_path / "c.pem", tmp_path / "k.pem")

    async def serve(reader, writer):
        writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0, ssl=tls)
    port = server.sockets[0].getsockname()[1]
    # Die zweite Adresse lauscht nicht: Würde der Zertifikatsfehler übersprungen, käme „verweigert“ heraus.
    resolve_to({"pve.example": ["127.0.0.1", "127.0.0.3"]})
    handle = _handle("net.outbound", "net.outbound:127.0.0.0/8", "net.outbound.insecure_tls")
    try:
        with pytest.raises(CertificateMismatch):
            async with handle.websocket(f"wss://pve.example:{port}/", pinned_sha256=PIN, open_timeout_s=5):
                pass
    finally:
        await handle.aclose()
        server.close()
        await server.wait_closed()


async def test_the_log_line_is_throttled_and_points_to_the_settings(resolve_to, caplog):
    resolve_to({"nas": ["127.0.1.1"]})
    handle = _handle("net.outbound")
    try:
        with caplog.at_level("WARNING", logger="nodvard_deck.ext"):
            for _ in range(3):
                with pytest.raises(OutboundLocalDenied):
                    await handle.get("http://nas/")
    finally:
        await handle.aclose()
    lines = [r.getMessage() for r in caplog.records if "gesperrt" in r.getMessage()]
    assert len(lines) == 1
    assert "Einstellungen" in lines[0] and "net.outbound:127.0.1.1" in lines[0]


async def test_the_core_handler_does_not_log_a_second_time(caplog):
    from fastapi.testclient import TestClient

    from nodvard_deck.main import create_app

    app = create_app()

    async def _local() -> None:
        raise OutboundLocalDenied("jellyfin", "127.0.0.1", "localhost")

    app.add_api_route("/api/v1/test-local-log", _local)
    app.router.routes.insert(app.state.ext_mount_index, app.router.routes.pop())
    with caplog.at_level("WARNING", logger="nodvard_deck.ext"):
        TestClient(app, raise_server_exceptions=False).get("/api/v1/test-local-log")
    assert not [r for r in caplog.records if "Berechtigung fehlt" in r.getMessage()]


async def test_shield_with_a_placeholder_address_gets_no_ban_on_127_0_0_1(ext_import):
    ollama = ext_import("shield", "nodvard_deck_ext_shield.ollama")
    manifest = load_manifest(REPO / "extensions" / "shield" / "extension.toml")
    handle = HttpHandle(_PermissionChecker("shield", manifest.permissions), manifest.permissions)
    try:
        with pytest.raises(OutboundLocalDenied) as caught:
            await handle.get("http://0.0.0.0:11434/api/tags")
    finally:
        await handle.aclose()
    text = ollama._unreachable_text(caught.value)
    assert text.startswith(PLACEHOLDER) and "127.0.0.1" not in text.split(":")[0]


@pytest.mark.parametrize("provider", ["ollama", "openai_compat"])
async def test_shield_connection_test_recommends_loopback_or_https(ext_import, resolve_to, provider):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    ai = ext_import("shield", "nodvard_deck_ext_shield.ai")
    resolve_to({"mein-server": ["127.0.1.1"]})
    manifest = load_manifest(REPO / "extensions" / "shield" / "extension.toml")
    handle = HttpHandle(_PermissionChecker("shield", manifest.permissions), manifest.permissions)
    url = "http://mein-server:11434"
    ctx = SimpleNamespace(
        http=handle,
        settings=SimpleNamespace(get=AsyncMock(return_value={
            "ai_provider": provider, f"{provider}_url": url, f"{provider}_model": "demo",
        })),
        secrets=SimpleNamespace(exists=AsyncMock(return_value=False)),
    )
    try:
        with pytest.raises(OutboundLocalDenied) as caught:
            await handle.get(f"{url}/api/tags")
        result = await ai.test_connection(ctx, "primary")
    finally:
        await handle.aclose()
    expected = f"{HOME_OR_DNS}: 'mein-server' zeigt auf 127.0.1.1, also auf eine Adresse von Deck selbst."
    assert str(caught.value) == expected
    assert result["ok"] is False and result["error_code"] == "unreachable"
    message = result["message"]
    assert "127.0.1.1" in message
    assert HOME not in message
    assert "127.0.0.1 oder ::1" in message
    assert "im Heimnetz HTTPS" in message


class _Refusing:
    def __init__(self, exc):
        self.exc = exc

    async def request(self, *args, **kwargs):
        raise self.exc

    def stream(self, *args, **kwargs):
        raise self.exc


@pytest.mark.parametrize(
    ("folder", "module", "service_kw"),
    [
        ("jellyfin", "nodvard_deck_ext_jellyfin.transport", True),
        ("plex", "nodvard_deck_ext_plex.transport", True),
        ("qbittorrent", "nodvard_deck_ext_qbittorrent.transport", True),
        ("home-assistant", "nodvard_deck_ext_home_assistant.transport", True),
        ("synology", "nodvard_deck_ext_synology.transport", False),
    ],
)
def test_modules_with_a_classifier_show_the_advice_first(ext_import, folder, module, service_kw):
    transport = ext_import(folder, module)
    blocked = OutboundLocalDenied(folder, "127.0.0.1", "localhost")
    args = ("http://localhost/", "Dienst") if service_kw else ("http://localhost/",)
    text = str(transport._classify(blocked, *args))
    assert HOME in text and "nicht erlaubt" not in text
    for permission in ("net.outbound.insecure_tls", "net.outbound:nas.test"):
        other = str(transport._classify(PermissionDenied(folder, permission), *args))
        assert "nicht erlaubt" in other


@pytest.mark.parametrize(
    ("folder", "module"),
    [("npm", "nodvard_deck_ext_npm.transport"), ("pihole", "nodvard_deck_ext_pihole.transport")],
)
async def test_modules_with_send_show_the_advice_first(ext_import, folder, module):
    transport = ext_import(folder, module)

    class Boom(Exception):
        pass

    blocked = _Refusing(OutboundLocalDenied(folder, "127.0.0.1", "localhost"))
    with pytest.raises(Boom) as caught:
        await transport.send(blocked, "GET", "http://localhost/", service="Dienst", error_cls=Boom)
    assert HOME in str(caught.value) and "nicht erlaubt" not in str(caught.value)
    for permission in ("net.outbound.insecure_tls", "net.outbound:nas.test"):
        other = _Refusing(PermissionDenied(folder, permission))
        with pytest.raises(Boom) as caught:
            await transport.send(other, "GET", "https://x.example/", service="Dienst", error_cls=Boom)
        assert "nicht erlaubt" in str(caught.value)


async def test_uptime_kuma_shows_the_advice_first(ext_import):
    transport = ext_import("uptime-kuma", "nodvard_deck_ext_uptime_kuma.transport")
    with pytest.raises(transport.KumaError) as caught:
        await transport.get(_Refusing(OutboundLocalDenied("uptime-kuma", "127.0.0.1", "localhost")), "http://localhost/", service="Uptime Kuma")
    assert HOME in str(caught.value) and "nicht erlaubt" not in str(caught.value)
    for permission in ("net.outbound.insecure_tls", "net.outbound:nas.test"):
        with pytest.raises(transport.KumaError) as caught:
            await transport.get(_Refusing(PermissionDenied("uptime-kuma", permission)), "https://x.example/", service="Uptime Kuma")
        assert "nicht erlaubt" in str(caught.value)


def test_the_sdk_class_lets_modules_tell_a_blocked_target_apart():
    import pickle

    from nodvard_sdk import TargetAddressBlocked

    err = OutboundLocalDenied("jellyfin", "127.0.0.1", "localhost")
    assert isinstance(err, TargetAddressBlocked) and isinstance(err, PermissionDenied)
    assert err.permission == "net.outbound:127.0.0.1" and err.address == "127.0.0.1"
    again = pickle.loads(pickle.dumps(err))
    assert str(again) == str(err) and again.host == "localhost"
    plain = TargetAddressBlocked("x", "169.254.169.254", "Satz für Anwender.")
    assert str(pickle.loads(pickle.dumps(plain))) == "Satz für Anwender."
    assert not isinstance(PermissionDenied("x", "net.outbound:nas.test"), TargetAddressBlocked)


async def test_nextcloud_keeps_its_sentence_for_other_refused_targets(ext_import):
    serverinfo = ext_import("nextcloud", "nodvard_deck_ext_nextcloud.serverinfo")

    class Refusing:
        def stream(self, *args, **kwargs):
            raise PermissionDenied("nextcloud", "net.outbound:nas.test")

    with pytest.raises(serverinfo.ServerInfoError) as caught:
        await serverinfo.fetch(Refusing(), "https://nas.test", token="t")
    assert "nicht erlaubt" in str(caught.value) and "Permission" not in str(caught.value)
