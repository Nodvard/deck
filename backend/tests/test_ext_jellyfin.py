"""Tests für die Jellyfin-Erweiterung; Jellyfin ist ein `httpx.MockTransport`."""

from __future__ import annotations

import asyncio
import gzip
import importlib
import json
import logging
import re
import sys
from collections.abc import Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from nodvard_deck.core import vault
from nodvard_deck.ext.runtime import get_extension_runtime
from nodvard_deck.models import AuditEntry, ExtensionRecord, Secret
from nodvard_deck.services import extension_settings
from nodvard_deck.services import extensions as extensions_service
from nodvard_sdk import CertificateMismatch
from nodvard_sdk.errors import PermissionDenied
from sqlalchemy import select

from extension_test_support import enable_module

REPO_EXTENSIONS_DIR = Path(__file__).resolve().parents[2] / "extensions"


class _ExtModule:
    """Ein Modul der Erweiterung, geladen erst beim Zugriff im Test, wenn die Fixture den Pfad gesetzt hat."""

    def __init__(self, name: str) -> None:
        self._name = f"nodvard_deck_ext_jellyfin.{name}"

    def __getattr__(self, attr: str) -> Any:
        return getattr(importlib.import_module(self._name), attr)


parse = _ExtModule("parse")
transport = _ExtModule("transport")
jf_client = _ExtModule("client")
jf_config = _ExtModule("config")
jf_models = _ExtModule("models")
jf_service = _ExtModule("service")
jf_widgets = _ExtModule("widgets")

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "jellyfin"
FIXTURE_FILES = ("system_info.json", "sessions.json", "item_counts.json", "latest_items.json")
BASE = "http://jellyfin.example.com:8096"
KEY = "7c1f93e0a2b84d5c9e6f10a3b5d7c2e4"
PIN = ":".join(["AB"] * 32)
EXT = "jellyfin"
API = "/api/v1/ext/jellyfin"
AUTH_HEADER = f'MediaBrowser Token="{KEY}"'


@pytest.fixture(autouse=True)
def _jellyfin_on_path(monkeypatch):
    monkeypatch.syspath_prepend(str(REPO_EXTENSIONS_DIR / "jellyfin" / "src"))
    yield
    for name in list(sys.modules):
        if name.startswith(("nodvard_deck_ext_", "lattice_ext_")):
            del sys.modules[name]


def _json(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def _session(user: str, title: str, **playing: Any) -> dict[str, Any]:
    return {
        "UserName": user, "Client": "Jellyfin Web", "DeviceName": f"Gerät {user}",
        "NowPlayingItem": {"Name": title, "Type": "Movie", "RunTimeTicks": 1000},
        "PlayState": {"PositionTicks": 500, "IsPaused": False, "PlayMethod": "DirectPlay", **playing},
    }


def test_fixtures_hold_no_private_addresses():
    text = "".join((FIXTURES / name).read_text(encoding="utf-8") for name in FIXTURE_FILES)
    for address in re.findall(r"\b(?:\d{1,3}\.){3}\d{1,3}\b", text):
        assert address.startswith("203.0.113."), address
    for host in re.findall(r"https?://([^/\s\"':]+)", text):
        assert host in ("203.0.113.20", "example.com") or host.endswith(".example.com"), host
    assert KEY not in text


def test_system_info_fixture_gives_name_and_version():
    assert parse.parse_system_info(_json("system_info.json")) == parse.ServerInfo(name="Heimkino", version="10.10.7")


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ({"ServerName": "Keller", "Version": "10.11.0-rc1"}, ("Keller", "10.11.0-rc1")),
        ({"Id": "abc"}, (None, None)),
        ({"ServerName": 5, "Version": ["10"], "Id": "abc"}, (None, None)),
        ({"Version": "<script>alert(1)</script>"}, (None, None)),
        ({"ServerName": "N" * 200}, ("N" * 79 + "…", None)),
        ({"Version": "9" * 80}, (None, None)),
        ({"foo": "bar"}, None),
        ({}, None),
        ([], None),
        ("Jellyfin", None),
        (None, None),
    ],
)
def test_system_info_is_read_defensively(body, expected):
    assert parse.parse_system_info(body) == (None if expected is None else parse.ServerInfo(*expected))


def test_sessions_fixture_lists_only_running_playbacks_with_who_what_and_how():
    playbacks = parse.parse_sessions(_json("sessions.json"))
    assert playbacks is not None
    assert [p.model_dump() for p in playbacks] == [
        {
            "title": "Der Beispielfilm", "kind": "movie", "series": None, "season": None, "episode": None, "artist": None,
            "year": 2019, "user": "anna", "device": "Firefox", "client": "Jellyfin Web", "play_method": "direct_play",
            "transcoding": False, "progress_percent": 25, "paused": False,
        },
        {
            "title": "Der Besuch", "kind": "episode", "series": "Die Beispielserie", "season": 2, "episode": 5, "artist": None,
            "year": None, "user": "ben", "device": "Wohnzimmer-TV", "client": "Jellyfin Android TV", "play_method": "transcode",
            "transcoding": True, "progress_percent": 33, "paused": True,
        },
    ]


@pytest.mark.parametrize(
    ("play_state", "info", "expected"),
    [
        ({"PlayMethod": "Transcode"}, None, "transcode"),
        ({"PlayMethod": "DirectStream"}, None, "direct_stream"),
        ({"PlayMethod": "DirectPlay"}, None, "direct_play"),
        ({"PlayMethod": "DirectPlay"}, {"IsVideoDirect": False, "IsAudioDirect": False}, "direct_play"),
        ({"PlayMethod": "DirectStream"}, {"IsVideoDirect": True, "IsAudioDirect": False}, "transcode"),
        ({"PlayMethod": "DirectStream"}, {"IsVideoDirect": True, "IsAudioDirect": True}, "direct_stream"),
        ({}, {"IsVideoDirect": False, "IsAudioDirect": True}, "transcode"),
        ({}, {"IsVideoDirect": True, "IsAudioDirect": True}, "direct_stream"),
        ({}, {}, "transcode"),
        ({}, None, None),
        ({"PlayMethod": "Unbekannt"}, None, None),
        ({"PlayMethod": 0}, "kein Objekt", None),
    ],
)
def test_transcoding_is_decided_from_the_play_method_and_the_transcoding_info(play_state, info, expected):
    session = {"UserName": "u", "NowPlayingItem": {"Name": "T"}, "PlayState": play_state}
    if info is not None:
        session["TranscodingInfo"] = info
    playbacks = parse.parse_sessions([session])
    assert playbacks is not None
    assert (playbacks[0].play_method, playbacks[0].transcoding) == (expected, expected == "transcode")


@pytest.mark.parametrize(
    ("position", "total", "expected"),
    [(500, 1000, 50), (0, 1000, 0), (1000, 1000, 100), (1500, 1000, 100), (999, 1000, 99), (5.0, 10.0, 50), (-1, 1000, None),
     (500, 0, None), (500, None, None), (None, 1000, None), (True, 1000, None), ("500", 1000, None), (float("nan"), 10, None)],
)
def test_progress_is_a_percentage_or_empty(position, total, expected):
    body = [{"NowPlayingItem": {"Name": "T", "RunTimeTicks": total}, "PlayState": {"PositionTicks": position}}]
    playbacks = parse.parse_sessions(body)
    assert playbacks is not None and playbacks[0].progress_percent == expected


def test_playbacks_are_sorted_and_music_shows_the_artist():
    body = [
        _session("zoe", "b-Titel"),
        _session("Anna", "Z-Titel"),
        _session("anna", "a-Titel"),
        {"UserName": "dj", "NowPlayingItem": {"Name": "Lied", "Type": "Audio", "Artists": ["Band A", "Band B"], "AlbumArtist": "Sampler", "IndexNumber": 7, "ParentIndexNumber": 1}},
        {"UserName": "dj2", "NowPlayingItem": {"Name": "Lied 2", "Type": "Audio", "Artists": [], "AlbumArtist": "Sampler"}},
        {"UserName": "ohne"},
        {"UserName": "ohne2", "NowPlayingItem": None},
        {"UserName": "ohne3", "NowPlayingItem": "kaputt"},
    ]
    playbacks = parse.parse_sessions(body)
    assert playbacks is not None
    assert [(p.user, p.title) for p in playbacks] == [
        ("anna", "a-Titel"), ("Anna", "Z-Titel"), ("dj", "Lied"), ("dj2", "Lied 2"), ("zoe", "b-Titel"),
    ]
    dj, dj2 = playbacks[2], playbacks[3]
    assert (dj.artist, dj.season, dj.episode) == ("Band A", None, None), "bei Musik sind Staffel und Folge keine Spurnummer"
    assert dj2.artist == "Sampler"


def test_broken_session_fields_never_crash():
    long_name = "N" * 200
    body: list[Any] = [
        "kein Objekt", 7, None, [], {},
        {"NowPlayingItem": {}, "PlayState": "kaputt", "TranscodingInfo": 5},
        {"NowPlayingItem": {"Name": long_name, "Type": ["Episode"], "RunTimeTicks": "viel"}, "UserName": 5, "DeviceName": {"x": 1}, "Client": None},
        {"NowPlayingItem": {"Name": "Zeile 1\nZeile 2\x00\x07\u202e<b>x</b>", "Type": "Episode", "SeriesName": 7, "ParentIndexNumber": "2", "IndexNumber": -4}},
        {"NowPlayingItem": {"Name": "Jahr", "Type": "Movie", "ProductionYear": 99999999}},
    ]
    playbacks = parse.parse_sessions(body)
    assert playbacks is not None and len(playbacks) == 4
    by_title = {p.title: p for p in playbacks}
    assert parse.UNKNOWN_TITLE in by_title
    empty = by_title[parse.UNKNOWN_TITLE]
    assert (empty.user, empty.device, empty.kind, empty.play_method, empty.progress_percent, empty.paused) == (None, None, "other", None, None, False)
    assert len(by_title["N" * 79 + "…"].title) == 80
    steuer = by_title["Zeile 1 Zeile 2 <b>x</b>"]
    assert (steuer.kind, steuer.series, steuer.season, steuer.episode) == ("episode", None, None, None)
    assert by_title["Jahr"].year is None


@pytest.mark.parametrize("body", [{}, "text", 5, None, {"Sessions": []}])
def test_sessions_that_are_not_a_list_are_refused(body):
    assert parse.parse_sessions(body) is None


def test_counts_fixture_and_odd_values():
    counts = parse.parse_counts(_json("item_counts.json"))
    assert counts is not None
    assert counts.model_dump() == {
        "movies": 482, "series": 37, "episodes": 1296, "albums": 318, "songs": 4210, "music_videos": 0, "box_sets": 12, "books": 0,
    }
    odd = parse.parse_counts({"MovieCount": "viele", "SeriesCount": -1, "EpisodeCount": True, "AlbumCount": 3.0, "SongCount": None})
    assert odd is not None
    assert (odd.movies, odd.series, odd.episodes, odd.albums, odd.songs) == (None, None, None, 3, None)
    assert parse.parse_counts({}) is not None
    for body in ([], "x", None, 3):
        assert parse.parse_counts(body) is None


def test_latest_fixture_keeps_the_order_and_reads_dates():
    entries = parse.parse_items_entries(_json("latest_items.json"))
    assert entries is not None
    latest = [entry.item for entry in entries]
    assert [(i.kind, i.series, i.season, i.episode, i.title, i.year) for i in latest] == [
        ("movie", None, None, None, "Der zweite Beispielfilm", 2024),
        ("episode", "Die Beispielserie", 2, 5, "Der Besuch", None),
        ("episode", "Die Beispielserie", 2, 4, "Die Abreise", None),
        ("episode", "Eine andere Serie", 1, 1, "Pilot", None),
        ("movie", None, None, None, "Ein alter Beispielfilm", 1987),
    ]
    assert latest[0].added_at is not None and latest[0].added_at.isoformat() == "2026-10-11T18:22:31+00:00"


def test_latest_dates_and_broken_entries():
    entries = parse.parse_items_entries({"Items": [
        {"Name": "A", "DateCreated": "kein Datum"}, {"Name": "B", "DateCreated": 5}, {"Name": "C", "DateCreated": "2026-10-01T10:00:00"},
        {"Name": "D", "DateCreated": "2026-10-01T10:00:00.1234567+02:00"}, "kaputt", None, 3, {},
    ]})
    assert entries is not None
    latest = [entry.item for entry in entries]
    assert [i.title for i in latest] == ["A", "B", "C", "D", parse.UNKNOWN_TITLE]
    assert [i.added_at is not None for i in latest] == [False, False, True, True, False]
    assert latest[2].added_at is not None and latest[2].added_at.utcoffset() is not None, "ohne Zone gilt UTC"


@pytest.mark.parametrize("body", [{}, {"Items": "x"}, {"Items": None}, [], "x", None])
def test_latest_without_an_items_list_is_refused(body):
    assert parse.parse_items_entries(body) is None


def test_titles_for_the_tile():
    def media(**over: Any) -> jf_models.Media:
        base: dict[str, Any] = {"title": "T", "kind": "movie", "series": None, "season": None, "episode": None, "artist": None, "year": None}
        return jf_models.Media(**{**base, **over})

    assert jf_widgets.media_title(media()) == "T"
    assert jf_widgets.media_title(media(year=2019)) == "T (2019)"
    assert jf_widgets.media_title(media(kind="episode", series="Serie", season=1, episode=3)) == "Serie S01E03 · T"
    assert jf_widgets.media_title(media(kind="episode", series="Serie")) == "Serie · T"
    assert jf_widgets.media_title(media(kind="episode", season=2)) == "S02 · T"
    assert jf_widgets.media_title(media(kind="episode", episode=9)) == "E09 · T"
    assert jf_widgets.media_title(media(kind="audio", artist="Band")) == "Band – T"
    assert jf_widgets.media_title(media(kind="audio")) == "T"
    assert (jf_widgets.episode_code(None, None), jf_widgets.episode_code(12, 104)) == ("", "S12E104")
    assert [jf_widgets.number_text(n) for n in (0, 999, 1000, 1296, 1234567)] == ["0", "999", "1.000", "1.296", "1.234.567"]


def test_base_url_is_normalized_and_credentials_are_refused():
    assert jf_config.normalize_base_url("http://jellyfin.example.com:8096/") == BASE
    assert jf_config.normalize_base_url(" https://jellyfin.example.com/jellyfin/ ") == "https://jellyfin.example.com/jellyfin"
    assert jf_config.normalize_base_url("http://203.0.113.20:8096/?x=1#y") == "http://203.0.113.20:8096"
    assert jf_config.normalize_base_url("http://203.0.113.20:8096/web/index.html#!/home.html") == "http://203.0.113.20:8096"
    assert jf_config.normalize_base_url("https://jellyfin.example.com/jellyfin/web/") == "https://jellyfin.example.com/jellyfin"
    assert jf_config.normalize_base_url("http://jellyfin.test/jellyfin") == "http://jellyfin.test/jellyfin"
    for bad in ("jellyfin.example.com:8096", "ftp://jellyfin.example.com", "http://", "http://user:" + "pw@jellyfin.example.com", "http://@jellyfin.example.com", "http://jellyfin.example.com:999999", ""):
        with pytest.raises(ValueError):
            jf_config.normalize_base_url(bad)


def test_fingerprint_is_normalized_or_refused():
    assert jf_config.normalize_fingerprint(None) is None and jf_config.normalize_fingerprint("  ") is None
    assert jf_config.normalize_fingerprint("ab" * 32) == PIN
    assert jf_config.normalize_fingerprint(PIN.replace(":", " ").lower()) == PIN
    for bad in ("kaputt", "AB:CD", 5, "A" * 300, ["x"]):
        with pytest.raises(ValueError):
            jf_config.normalize_fingerprint(bad)


def test_read_connections_flags_unusable_entries_without_dropping_the_rest():
    configs = jf_config.read_connections({"connections": [
        {"name": "a", "base_url": "http://a.example.com:8096/", "tls_insecure_skip_verify": True},
        {"name": "a", "base_url": "http://zweite.example.com"},
        {"name": "b", "base_url": "http://user:" + "pw@b.example.com"},
        {"name": "e", "base_url": "https://e.example.com", "tls_fingerprint_sha256": "kaputt", "tls_insecure_skip_verify": True},
        {"name": "f", "base_url": "http://f.example.com", "tls_fingerprint_sha256": PIN},
        {"name": "g", "base_url": "https://g.example.com", "tls_fingerprint_sha256": "ab" * 32, "tls_insecure_skip_verify": True},
        {"name": "mit Leerzeichen", "base_url": "http://h.example.com"},
        {"name": " ", "base_url": "http://leer.example.com"},
        "kaputt",
    ]})
    assert [c.name for c in configs] == ["a", "a", "b", "e", "f", "g", "mit Leerzeichen"]
    first = configs[0]
    assert (first.base_url, first.insecure_tls, first.pin, first.problem) == ("http://a.example.com:8096", True, None, None)
    assert "mehrfach vergeben" in (configs[1].problem or "")
    assert "ungültig" in (configs[2].problem or "") and "pw" not in (configs[2].problem or "") and configs[2].base_url is None
    assert "Fingerabdruck" in (configs[3].problem or "") and "ungültig" in (configs[3].problem or "")
    assert "nur für https://" in (configs[4].problem or "")
    assert (configs[5].pin, configs[5].problem) == (PIN, None)
    assert "Kurzname" in (configs[6].problem or "")
    assert jf_config.read_connections({}) == [] and jf_config.read_connections({"connections": "x"}) == []


class _Http:
    """Was `transport.get()` von `ctx.http` braucht."""

    def __init__(self, handler: Callable[[httpx.Request], Any]) -> None:
        self._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        self.calls: list[dict[str, Any]] = []

    def stream(self, method: str, url: str, *, insecure_tls: bool = False, pinned_sha256: str | None = None, **kwargs: Any):
        self.calls.append({"insecure_tls": insecure_tls, "pinned_sha256": pinned_sha256, **kwargs})
        return self._client.stream(method, url, **kwargs)


@pytest.mark.asyncio
async def test_transport_stops_reading_a_huge_answer_early():
    sent = 0

    async def body():
        nonlocal sent
        for _ in range(100):
            sent += 1
            yield b"x" * (1024 * 1024)

    http = _Http(lambda request: httpx.Response(200, content=body()))
    with pytest.raises(transport.JellyfinError) as caught:
        await transport.get(http, f"{BASE}/Sessions", service="Jellyfin „jf“", max_bytes=transport.MAX_LIST_BYTES)
    assert caught.value.state == "error"
    assert "ungewöhnlich große Antwort (mehr als 4 MB)" in str(caught.value)
    assert sent <= 6, "nach dem Limit wird nicht weitergelesen"
    assert (transport.MAX_LIST_BYTES, transport.MAX_SMALL_BYTES, transport.TOTAL_TIMEOUT_S) == (4 * 1024 * 1024, 1024 * 1024, 30.0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("available", "message", "remaining"),
    [(12, "ungewöhnlich große Antwort", 5), (6, "insgesamt zu viele Daten", 0)],
)
async def test_transport_charges_the_full_received_chunk(available, message, remaining):
    async def body():
        yield b"1234567"

    budget = transport.ResponseBudget(available)
    http = _Http(lambda request: httpx.Response(200, content=body()))
    with pytest.raises(transport.JellyfinError, match=message):
        await transport.get(http, f"{BASE}/Items", service="Jellyfin", max_bytes=4, budget=budget)
    assert budget.remaining == remaining


@pytest.mark.asyncio
async def test_transport_explains_compression():
    sent = 0
    encodings: list[str] = []

    async def body():
        nonlocal sent
        sent += 1
        yield gzip.compress(b"{}")

    def reply(request: httpx.Request) -> httpx.Response:
        encodings.append(request.headers["Accept-Encoding"])
        return httpx.Response(200, headers={"Content-Encoding": "gzip"}, content=body())

    with pytest.raises(transport.JellyfinError, match="Prüfe, ob ein Proxy vor Jellyfin.*komprimiert"):
        await transport.get(_Http(reply), f"{BASE}/System/Info", service="Jellyfin")
    assert encodings == ["identity"]
    assert sent == 0


@pytest.mark.asyncio
async def test_compressed_error_keeps_http_status():
    sent = False

    async def body():
        nonlocal sent
        sent = True
        yield gzip.compress(b"{}")

    http = _Http(lambda request: httpx.Response(500, headers={"Content-Encoding": "gzip"}, content=body()))
    jellyfin = jf_client.JellyfinClient(http, name="jf", base_url=BASE, api_key=KEY)
    with pytest.raises(transport.JellyfinError, match="HTTP 500"):
        await jellyfin.system_info()
    assert not sent


@pytest.mark.asyncio
async def test_transport_gives_up_after_the_total_time_limit():
    async def slow(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(5)
        return httpx.Response(200)

    with pytest.raises(transport.Unreachable) as caught:
        await transport.get(_Http(slow), f"{BASE}/System/Info", service="Jellyfin", total_timeout_s=0.05)
    assert "antwortet nicht (Zeitüberschreitung)" in str(caught.value)


@pytest.mark.asyncio
async def test_transport_passes_the_tls_choice_and_returns_other_status_codes():
    http = _Http(lambda request: httpx.Response(503, content=b"nope"))
    reply = await transport.get(http, "https://jellyfin.example.com/System/Info", service="x", insecure_tls=True)
    assert (reply.status_code, reply.body) == (503, b"nope")
    assert http.calls[0]["insecure_tls"] is True and http.calls[0]["pinned_sha256"] is None

    # Mit Fingerabdruck geht nur er hinaus, nie zusammen mit dem Schalter (ctx.http lehnt beides zusammen ab).
    pinned = _Http(lambda request: httpx.Response(200, content=b"{}"))
    await transport.get(pinned, "https://jellyfin.example.com/System/Info", service="x", insecure_tls=True, pin=PIN)
    assert pinned.calls[0]["pinned_sha256"] == PIN and pinned.calls[0]["insecure_tls"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "state", "fragment"),
    [
        (httpx.ReadTimeout("timed out"), "unreachable", "antwortet nicht (Zeitüberschreitung)"),
        (httpx.ConnectTimeout("timed out"), "unreachable", "antwortet nicht (Zeitüberschreitung)"),
        (httpx.ConnectError("[Errno 111] Connection refused"), "unreachable", "lehnt die Verbindung ab"),
        (httpx.ConnectError("[Errno -2] Name or service not known"), "unreachable", "lässt sich nicht auflösen"),
        (httpx.ConnectError("[Errno 113] No route to host"), "unreachable", "ist nicht erreichbar. Prüfe Adresse und Port"),
        (httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: self-signed certificate"), "error", "Fingerabdruck des Zertifikats ein"),
        (httpx.ConnectError("[SSL: WRONG_VERSION_NUMBER] wrong version number"), "error", "Verschlüsselung passt nicht zum Port"),
        (httpx.RemoteProtocolError("illegal header line: bytearray(b'X-Geheim: abc')"), "error", "Verbindung abgebrochen oder eine fehlerhafte Antwort"),
        (httpx.LocalProtocolError("Illegal header value b'MediaBrowser Token=xyz'"), "error", "fehlerhafte Antwort"),
        (httpx.DecodingError("Error -3 while decompressing data: Geheim"), "error", "fehlerhafte Antwort"),
        (ValueError("irgendwas mit Geheim"), "error", "ließ sich nicht senden"),
    ],
)
async def test_transport_error_sentences(error, state, fragment):
    def boom(request: httpx.Request) -> httpx.Response:
        raise error

    with pytest.raises(transport.JellyfinError) as caught:
        await transport.get(_Http(boom), f"{BASE}/System/Info", service="Jellyfin „jf“")
    assert caught.value.state == state
    assert fragment in str(caught.value)
    for secret in ("X-Geheim", "xyz", "Geheim", "self-signed"):
        assert secret not in str(caught.value), "der Text der Ausnahme wird nicht zitiert"
    assert caught.value.__cause__ is None and caught.value.__context__ is None


@pytest.mark.asyncio
async def test_transport_says_when_the_core_refuses_the_target():
    def refuse(request: httpx.Request) -> httpx.Response:
        raise PermissionDenied("jellyfin", "net.outbound")

    with pytest.raises(transport.JellyfinError) as caught:
        await transport.get(_Http(refuse), f"{BASE}/System/Info", service="Jellyfin „jf“")
    assert "nicht erlaubt" in str(caught.value) and "net.outbound" in str(caught.value) and caught.value.__cause__ is None


@pytest.mark.asyncio
@pytest.mark.parametrize("wrapped", [True, False])
async def test_transport_knows_a_changed_certificate(wrapped):
    mismatch = CertificateMismatch(PIN, ":".join(["CD"] * 32))
    error: Exception = mismatch
    if wrapped:
        error = httpx.ConnectError("[SSL] handshake")
        error.__cause__ = mismatch

    def boom(request: httpx.Request) -> httpx.Response:
        raise error

    with pytest.raises(transport.JellyfinError) as caught:
        await transport.get(_Http(boom), "https://jellyfin.example.com/System/Info", service="Jellyfin „jf“", pin=PIN)
    text = str(caught.value)
    assert "anderes Zertifikat als das gemerkte" in text and "nicht der API-Schlüssel" in text
    assert "CD:CD" not in text and "AB:AB" not in text, "keine Fingerabdrücke im Satz"
    assert caught.value.__cause__ is None and caught.value.__context__ is None


class FakeJellyfin:
    """Jellyfin-Nachbau; Anmeldung per `MediaBrowser Token="..."`."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.insecure_requests: list[httpx.Request] = []
        self.pinned_requests: list[httpx.Request] = []
        self.pinned_error: Exception | None = None
        self.key = KEY
        self.info = _json("system_info.json")
        self.sessions = _json("sessions.json")
        self.counts = _json("item_counts.json")
        self.latest = _json("latest_items.json")
        self.users: list[dict[str, Any]] = [
            {
                "Id": "3c4d5e6f708192a3b4c5d6e7f8091a2b",
                "Name": "anna",
                "Policy": {"IsAdministrator": True, "IsDisabled": False, "EnableAllFolders": True},
                "Configuration": {"HidePlayedInLatest": True},
            }
        ]
        self.media_folders: dict[str, Any] = {
            "Items": [
                {"Id": "lib-movies", "Name": "Filme", "CollectionType": "movies"},
                {"Id": "lib-tv", "Name": "Serien", "CollectionType": "tvshows"},
            ]
        }
        self.latest_by_parent: dict[str, list[dict[str, Any]]] | None = None
        self.box_sets: dict[str, dict[str, Any]] = {}
        self.overrides: dict[str, Callable[[httpx.Request], Any]] = {}
        self.error: Exception | None = None

    def show_played(self) -> None:
        self.users[0]["Configuration"]["HidePlayedInLatest"] = False

    def _latest_reply(self, request: httpx.Request) -> Any:
        parent_id = request.url.params.get("ParentId")
        if self.latest_by_parent is not None and parent_id is not None:
            items = self.latest_by_parent.get(parent_id, [])
        else:
            items = self.latest.get("Items", []) if isinstance(self.latest, dict) else self.latest
            if isinstance(items, list) and parent_id == "lib-movies":
                items = [i for i in items if isinstance(i, dict) and i.get("Type") == "Movie"]
            if isinstance(items, list) and parent_id == "lib-tv":
                items = [i for i in items if isinstance(i, dict) and i.get("Type") != "Movie"]
        if not isinstance(items, list):
            return items
        if (
            self.box_sets
            and request.url.path == "/Items"
            and self.info["Version"].startswith("12.")
            and request.url.params.get("CollapseBoxSetItems") != "false"
        ):
            collapsed = {}
            for item in items:
                box_set = self.box_sets.get(item.get("Id")) if item.get("Type") == "Movie" else None
                entry = box_set or item
                collapsed[entry["Id"]] = entry
            items = sorted(collapsed.values(), key=lambda item: item["DateCreated"], reverse=True)
        start = int(request.url.params.get("StartIndex", 0))
        limit = int(request.url.params.get("Limit", len(items)))
        return items[start:start + limit]

    def handler(self, request: httpx.Request) -> Any:
        self.requests.append(request)
        if self.error is not None:
            raise self.error
        path = request.url.path
        if path in self.overrides:
            return self.overrides[path](request)
        if request.headers.get("Authorization") != f'MediaBrowser Token="{self.key}"':
            return httpx.Response(401, text="Unauthorized")
        if path == "/Items/Latest" or (path.startswith("/Users/") and path.endswith("/Items/Latest")):
            return httpx.Response(200, json=self._latest_reply(request))
        if path == "/Items":
            return httpx.Response(200, json={"Items": self._latest_reply(request)})
        answers = {
            "/System/Info": self.info,
            "/Sessions": self.sessions,
            "/Items/Counts": self.counts,
            "/Users": self.users,
            "/Library/MediaFolders": self.media_folders,
        }
        if path in answers:
            return httpx.Response(200, json=answers[path])
        return httpx.Response(404, text="Not Found")

    def insecure_handler(self, request: httpx.Request) -> Any:
        self.insecure_requests.append(request)
        return self.handler(request)

    def pinned_handler(self, request: httpx.Request) -> Any:
        self.pinned_requests.append(request)
        if self.pinned_error is not None:
            raise self.pinned_error
        return self.handler(request)

    def paths(self) -> list[str]:
        return [r.url.path for r in self.requests]


async def _login(client, username="owner1", password="correct-horse-battery") -> dict:
    await client.post("/api/v1/auth/bootstrap", json={"username": username, "password": password, "setup_code": "TEST-CODE-2345"})
    login = await client.post("/api/v1/auth/login", json={"username": username, "password": password})
    assert login.status_code == 200, login.text
    return {"Authorization": f"Bearer {login.json()['access_token']}"}


async def _enable(client, db_session, test_settings) -> tuple[dict, FakeJellyfin]:
    test_settings.extensions_dir = REPO_EXTENSIONS_DIR
    await extensions_service.discover_and_sync(db_session, test_settings)
    headers = await _login(client)
    enabled = await enable_module(client, f"/api/v1/extensions/{EXT}/enable", headers=headers)
    assert enabled.status_code == 200, enabled.text

    fake = FakeJellyfin()
    http = get_extension_runtime().loaded[EXT].ctx.http
    http._client = httpx.AsyncClient(transport=httpx.MockTransport(fake.handler))
    http._insecure_client = httpx.AsyncClient(transport=httpx.MockTransport(fake.insecure_handler))
    # Ein Client mit gemerktem Fingerabdruck wird je Fingerabdruck gebaut; hier steht der Nachbau schon bereit.
    http._pinned_clients[bytes.fromhex(PIN.replace(":", ""))] = httpx.AsyncClient(transport=httpx.MockTransport(fake.pinned_handler))
    return headers, fake


def _connection(name="jf", *, insecure=False, url=BASE, pin: str | None = None) -> dict:
    entry: dict[str, Any] = {"name": name, "base_url": url}
    if insecure:
        entry["tls_insecure_skip_verify"] = True
    if pin:
        entry["tls_fingerprint_sha256"] = pin
    return entry


async def _configure(client, headers, *connections: dict, key: str | None = KEY) -> None:
    saved = await client.put(f"/api/v1/extensions/{EXT}/settings", json={"current_password": "correct-horse-battery", "values": {"connections": list(connections)}}, headers=headers)
    assert saved.status_code == 200, saved.text
    if key is not None:
        for connection in connections:
            res = await client.put(
                f"/api/v1/extensions/{EXT}/secrets", json={"current_password": "correct-horse-battery", "label": f"jellyfin-key:{connection['name']}", "value": key}, headers=headers,
            )
            assert res.status_code == 204, res.text


async def _overview(client, headers, query: str = "") -> dict:
    res = await client.get(f"{API}/overview{query}", headers=headers)
    assert res.status_code == 200, res.text
    return res.json()


def _only(body: dict) -> dict:
    assert len(body["connections"]) == 1
    return body["connections"][0]


async def _widget(client, headers) -> dict:
    res = await client.get(f"{API}/widgets/status", headers=headers)
    assert res.status_code == 200, res.text
    return res.json()


def _service():
    return get_extension_runtime().loaded[EXT].instance._service


async def _health():
    loaded = get_extension_runtime().loaded[EXT]
    return await loaded.instance.health(loaded.ctx)


@pytest.mark.asyncio
async def test_extension_is_discovered_disabled_beta_and_registers_page_and_widget(client, db_session, test_settings):
    test_settings.extensions_dir = REPO_EXTENSIONS_DIR
    await extensions_service.discover_and_sync(db_session, test_settings)
    record = await db_session.get(ExtensionRecord, EXT)
    assert record is not None and record.state == "disabled"

    headers, _ = await _enable(client, db_session, test_settings)
    assert record.state == "enabled", record.last_error
    row = next(r for r in (await client.get("/api/v1/extensions", headers=headers)).json() if r["id"] == EXT)
    assert (row["name"], row["stage"], row["category"]) == ("Jellyfin", "beta", "servers")

    pages = (await client.get("/api/v1/pages", headers=headers)).json()
    page = next(p for p in pages if p["ext_id"] == EXT)
    assert (page["path"], page["component"], page["title"], page["stage"]) == ("/jellyfin", "JellyfinPage", "Jellyfin", "beta")
    widgets = [w for w in (await client.get("/api/v1/widgets", headers=headers)).json() if w["ext_id"] == EXT]
    assert [w["id"] for w in widgets] == ["status"]
    assert widgets[0]["view"]["item"]["badge"] == {"text": "{{ label }}", "tone": "{{ tone }}"}
    assert widgets[0]["data_endpoint"] == "widgets/status"

    bundle = await client.get(f"/api/v1/extensions/{EXT}/frontend/index.js")
    assert bundle.status_code == 200
    assert "JellyfinPage" in bundle.text


@pytest.mark.asyncio
async def test_manifest_asks_for_reading_only(client, db_session, test_settings):
    import tomllib

    manifest = tomllib.loads((REPO_EXTENSIONS_DIR / EXT / "extension.toml").read_text(encoding="utf-8"))
    assert manifest["extension"]["stage"] == "beta"
    assert manifest["extension"]["permissions"] == ["net.outbound", "net.outbound.insecure_tls", "secrets.read:jellyfin-*"]
    await _enable(client, db_session, test_settings)
    registered = get_extension_runtime().actions._specs
    assert [t for t, (ext_id, _spec) in registered.items() if ext_id == EXT] == [], "keine Aktion, nichts zum Freigeben"


@pytest.mark.asyncio
async def test_nothing_configured_is_reported_cleanly(client, db_session, test_settings):
    headers, fake = await _enable(client, db_session, test_settings)
    assert await _overview(client, headers) == {"connections": [], "summary": {"connections": 0, "playing": 0, "transcoding": 0}}
    widget = await _widget(client, headers)
    assert widget["data"] == [{
        "title": "Jellyfin nicht eingerichtet", "subtitle": "Unter Einstellungen → Erweiterungen → Jellyfin eintragen.",
        "label": "nicht eingerichtet", "tone": "neutral",
    }]
    health = await _health()
    assert health.healthy is False and "noch nicht eingerichtet" in health.message
    assert fake.requests == [], "ohne Einstellungen wird nichts angefragt"


@pytest.mark.asyncio
async def test_connection_without_key_is_not_configured(client, db_session, test_settings):
    headers, fake = await _enable(client, db_session, test_settings)
    await _configure(client, headers, _connection(), key=None)

    connection = _only(await _overview(client, headers))
    assert connection["state"] == "not_configured"
    assert connection["message"] == "Für jf fehlt der API-Schlüssel. Unter Einstellungen → Erweiterungen → Jellyfin eintragen."
    assert (connection["playbacks"], connection["playback_count"], connection["counts"], connection["latest"]) == (None, None, None, None)
    assert connection["transcoding_count"] is None
    rows = (await _widget(client, headers))["data"]
    assert rows == [{"title": "jf: nicht eingerichtet", "subtitle": connection["message"], "label": "nicht eingerichtet", "tone": "neutral"}]
    assert fake.requests == []

    # Den Schlüssel nachtragen: gilt sofort, auch innerhalb der 20 Sekunden des Zwischenspeichers.
    res = await client.put(f"/api/v1/extensions/{EXT}/secrets", json={"current_password": "correct-horse-battery", "label": "jellyfin-key:jf", "value": KEY}, headers=headers)
    assert res.status_code == 204
    assert _only(await _overview(client, headers))["state"] == "ok"


@pytest.mark.asyncio
async def test_widget_meta_says_not_configured_only_without_any_set_up_connection(client, db_session, test_settings):
    headers, fake = await _enable(client, db_session, test_settings)
    # Nichts eingetragen: die Übersicht darf die Kachel ausblenden; die übrigen `meta`-Felder bleiben.
    assert (await _widget(client, headers))["meta"] == {"connections": 0, "playing": 0, "transcoding": 0, "state": "not_configured"}

    # Eine Verbindung ohne Schlüssel ist ebenfalls nicht eingerichtet; die Textzeile bleibt für ältere Oberflächen.
    await _configure(client, headers, _connection(), key=None)
    widget = await _widget(client, headers)
    assert widget["meta"]["state"] == "not_configured" and widget["meta"]["connections"] == 1
    assert widget["data"][0]["label"] == "nicht eingerichtet"

    # Mit Schlüssel gilt die Verbindung als eingerichtet, auch wenn der Server nicht antwortet: Fehler bleiben sichtbar.
    await _configure(client, headers, _connection())
    fake.error = httpx.ConnectError("refused")
    widget = await _widget(client, headers)
    assert "state" not in widget["meta"] and widget["meta"]["connections"] == 1
    assert _only(await _overview(client, headers))["state"] == "unreachable"

    # Eine eingerichtete und eine nicht eingerichtete Verbindung: das Modul ist eingerichtet.
    await _configure(client, headers, _connection(), _connection("zwei"), key=None)
    res = await client.put(f"/api/v1/extensions/{EXT}/secrets", json={"current_password": "correct-horse-battery", "label": "jellyfin-key:jf", "value": KEY}, headers=headers)
    assert res.status_code == 204
    body = await _overview(client, headers)
    assert [c["state"] for c in body["connections"]] == ["unreachable", "not_configured"]
    widget = await _widget(client, headers)
    assert "state" not in widget["meta"] and widget["meta"]["connections"] == 2
    assert [row["label"] for row in widget["data"]] == ["nicht erreichbar", "nicht eingerichtet"]

@pytest.mark.asyncio
async def test_full_overview_shows_server_playbacks_libraries_and_new_media(client, db_session, test_settings, caplog):
    caplog.set_level(logging.DEBUG)
    headers, fake = await _enable(client, db_session, test_settings)
    fake.show_played()
    await _configure(client, headers, _connection())

    res = await client.get(f"{API}/overview", headers=headers)
    assert res.status_code == 200, res.text
    body = res.json()
    connection = _only(body)
    assert (connection["name"], connection["url"], connection["state"], connection["message"]) == ("jf", BASE, "ok", None)
    assert (connection["server_name"], connection["version"], connection["problems"]) == ("Heimkino", "10.10.7", [])
    assert connection["playback_count"] == 2
    assert connection["transcoding_count"] == 1
    assert [(p["user"], p["title"], p["transcoding"], p["paused"], p["progress_percent"]) for p in connection["playbacks"]] == [
        ("anna", "Der Beispielfilm", False, False, 25), ("ben", "Der Besuch", True, True, 33),
    ]
    assert connection["playbacks"][1]["series"] == "Die Beispielserie" and (connection["playbacks"][1]["season"], connection["playbacks"][1]["episode"]) == (2, 5)
    assert connection["counts"] == {"movies": 482, "series": 37, "episodes": 1296, "albums": 318, "songs": 4210, "music_videos": 0, "box_sets": 12, "books": 0}
    assert [i["title"] for i in connection["latest"]] == [
        "Der zweite Beispielfilm", "Die Beispielserie (2 Folgen)", "Pilot", "Ein alter Beispielfilm",
    ]
    assert connection["latest"][0]["added_at"] == "2026-10-11T18:22:31Z"
    assert body["summary"] == {"connections": 1, "playing": 2, "transcoding": 1}

    # Nur lesen, mit dem Schlüssel im Header; `/System/Info` zuerst (wird der Schlüssel abgelehnt, bleibt es dabei).
    assert fake.paths()[0] == "/System/Info"
    assert sorted(fake.paths()) == [
        "/Items/Counts", "/Items/Latest", "/Items/Latest", "/Library/MediaFolders", "/Sessions", "/System/Info", "/Users",
    ]
    assert {r.method for r in fake.requests} == {"GET"}
    assert all(r.headers["Authorization"] == AUTH_HEADER and r.headers["Accept"] == "application/json" for r in fake.requests)
    assert not any(name.lower().startswith(("x-emby", "x-mediabrowser")) for r in fake.requests for name in r.headers)
    assert all(KEY not in str(r.url) and not r.content for r in fake.requests)

    widget = await _widget(client, headers)
    assert widget["data"] == [
        {"title": "Der Beispielfilm (2019)", "subtitle": "anna · Firefox · 25 %", "label": "läuft", "tone": "good"},
        {
            "title": "Die Beispielserie S02E05 · Der Besuch", "subtitle": "ben · Wohnzimmer-TV · 33 % · transkodiert",
            "label": "pausiert", "tone": "neutral",
        },
        {
            "title": "Jellyfin 10.10.7",
            "subtitle": "jf · Heimkino · 2 Wiedergaben (1 transkodiert) · 482 Filme, 37 Serien, 1.296 Folgen, 318 Alben",
            "label": "2 laufen", "tone": "good",
        },
    ]
    assert widget["meta"] == {"connections": 1, "playing": 2, "transcoding": 1}

    # Der Schlüssel steht nirgends: weder in Antworten noch in Einstellungen, Protokoll oder Audit.
    settings = (await client.get(f"/api/v1/extensions/{EXT}/settings", headers=headers)).json()
    assert {s["label"]: s["is_set"] for s in settings["secrets"]} == {"jellyfin-key:jf": True}
    audit = (await db_session.execute(select(AuditEntry))).scalars().all()
    everything = res.text + json.dumps(widget) + json.dumps(settings) + caplog.text + json.dumps([a.detail or {} for a in audit], default=str)
    assert KEY not in everything


@pytest.mark.asyncio
async def test_latest_media_are_asked_per_library_with_grouping_and_music(client, db_session, test_settings):
    headers, fake = await _enable(client, db_session, test_settings)
    fake.show_played()
    await _configure(client, headers, _connection())
    await _overview(client, headers)
    latest_requests = [r for r in fake.requests if r.url.path == "/Items/Latest"]
    assert len(latest_requests) == 2
    assert {r.url.params["ParentId"] for r in latest_requests} == {"lib-movies", "lib-tv"}
    for request in latest_requests:
        params = dict(request.url.params)
        params.pop("ParentId")
        assert params == {
            "userId": "3c4d5e6f708192a3b4c5d6e7f8091a2b",
            "Limit": "50",
            "GroupItems": "false",
            "IncludeItemTypes": "Movie,Episode,Audio,AudioBook,MusicVideo,Video",
            "ExcludeLocationTypes": "Virtual",
            "Fields": "DateCreated",
            "EnableImages": "false",
            "EnableUserData": "false",
        }


@pytest.mark.asyncio
async def test_a_base_path_in_the_address_is_kept(client, db_session, test_settings):
    headers, fake = await _enable(client, db_session, test_settings)
    fake.show_played()
    await _configure(client, headers, _connection(url=f"{BASE}/jellyfin/"))
    fake.overrides.update({
        "/jellyfin/System/Info": lambda r: httpx.Response(200, json=fake.info),
        "/jellyfin/Sessions": lambda r: httpx.Response(200, json=[]),
        "/jellyfin/Items/Counts": lambda r: httpx.Response(200, json=fake.counts),
        "/jellyfin/Users": lambda r: httpx.Response(200, json=fake.users),
        "/jellyfin/Library/MediaFolders": lambda r: httpx.Response(200, json=fake.media_folders),
        "/jellyfin/Items/Latest": lambda r: httpx.Response(200, json=[]),
        "/jellyfin/Items": lambda r: httpx.Response(200, json={"Items": []}),
    })
    connection = _only(await _overview(client, headers))
    assert connection["state"] == "ok" and connection["playbacks"] == [] and connection["latest"] == []
    assert (connection["playback_count"], connection["transcoding_count"]) == (0, 0)
    assert sorted(fake.paths()) == [
        "/jellyfin/Items", "/jellyfin/Items", "/jellyfin/Items/Counts", "/jellyfin/Items/Latest", "/jellyfin/Items/Latest",
        "/jellyfin/Library/MediaFolders", "/jellyfin/Sessions", "/jellyfin/System/Info", "/jellyfin/Users",
    ]


@pytest.mark.asyncio
async def test_widget_when_nothing_is_playing_and_the_server_has_no_version(client, db_session, test_settings):
    headers, fake = await _enable(client, db_session, test_settings)
    await _configure(client, headers, _connection("heimkino"))
    fake.sessions = [{"UserName": "anna", "NowPlayingItem": None}]
    fake.info = {"ServerName": "heimkino"}
    fake.counts = {"MovieCount": 1, "SeriesCount": 0, "EpisodeCount": 0, "AlbumCount": 0}
    rows = (await _widget(client, headers))["data"]
    assert rows == [{"title": "Jellyfin", "subtitle": "heimkino · nichts läuft · 1 Film", "label": "nichts läuft", "tone": "neutral"}], (
        "der Servername gleicht dem Kurznamen: er steht nicht doppelt da"
    )


@pytest.mark.asyncio
async def test_widget_marks_a_transcoding_stream_and_names_the_connection_when_there_are_several(client, db_session, test_settings):
    headers, fake = await _enable(client, db_session, test_settings)
    await _configure(client, headers, _connection("eins"), _connection("zwei", url="http://zwei.example.com:8096"))
    fake.sessions = [_session("anna", "Film", PlayMethod="Transcode", PositionTicks=None)]
    fake.counts = {}
    rows = (await _widget(client, headers))["data"]
    assert rows[0] == {"title": "Film", "subtitle": "anna · Gerät anna · eins", "label": "transkodiert", "tone": "warn"}
    assert rows[1]["subtitle"] == "anna · Gerät anna · zwei"
    assert rows[2]["subtitle"].startswith("eins · Heimkino · 1 Wiedergabe (1 transkodiert)")
    assert len(rows) == 4


@pytest.mark.asyncio
async def test_widget_shows_at_most_ten_rows_and_says_how_many_playbacks_are_missing(client, db_session, test_settings):
    headers, fake = await _enable(client, db_session, test_settings)
    await _configure(client, headers, _connection())
    fake.sessions = [_session(f"u{i:03d}", f"Film {i}") for i in range(120)]
    rows = (await _widget(client, headers))["data"]
    assert len(rows) == jf_widgets.MAX_ROWS
    assert [r["title"] for r in rows[:8]] == [f"Film {i}" for i in range(8)]
    assert rows[8] == {"title": "… und 112 weitere Wiedergaben", "subtitle": "Alle stehen auf der Seite „Jellyfin“.", "label": "–", "tone": "neutral"}
    assert rows[9]["title"] == "Jellyfin 10.10.7" and rows[9]["label"] == "120 laufen"

    # Die Seite bekommt die ersten 50 und die Gesamtzahl.
    connection = _only(await _overview(client, headers))
    assert connection["playback_count"] == 120 and len(connection["playbacks"]) == 50

    # Passen alle genau, gibt es keine Schlusszeile.
    fake.sessions = [_session(f"u{i}", f"Film {i}") for i in range(9)]
    _service().clear()
    rows = (await _widget(client, headers))["data"]
    assert len(rows) == jf_widgets.MAX_ROWS and rows[8]["title"] == "Film 8"


@pytest.mark.asyncio
async def test_overview_counts_transcoding_playbacks_beyond_the_row_limit(client, db_session, test_settings):
    headers, fake = await _enable(client, db_session, test_settings)
    await _configure(client, headers, _connection())
    fake.sessions = [_session(f"u{i:03d}", f"Film {i}") for i in range(50)]
    fake.sessions.append(_session("z", "Ausgeblendeter Film", PlayMethod="Transcode"))

    body = await _overview(client, headers)
    connection = _only(body)
    assert connection["playback_count"] == 51 and len(connection["playbacks"]) == 50
    assert not any(p["transcoding"] for p in connection["playbacks"])
    assert body["summary"] == {"connections": 1, "playing": 51, "transcoding": 1}
    assert connection["transcoding_count"] == 1


@pytest.mark.asyncio
async def test_widget_counts_transcoding_playbacks_beyond_the_row_limit(client, db_session, test_settings):
    headers, fake = await _enable(client, db_session, test_settings)
    await _configure(client, headers, _connection())
    fake.sessions = [_session(f"u{i:03d}", f"Film {i}") for i in range(50)]
    fake.sessions.append(_session("z", "Ausgeblendeter Film", PlayMethod="Transcode"))

    widget = await _widget(client, headers)
    rows = widget["data"]
    assert len(rows) == jf_widgets.MAX_ROWS
    assert rows == [
        *[
            {"title": f"Film {i}", "subtitle": f"u{i:03d} · Gerät u{i:03d} · 50 %", "label": "läuft", "tone": "good"}
            for i in range(8)
        ],
        {
            "title": "… und 43 weitere Wiedergaben", "subtitle": "Alle stehen auf der Seite „Jellyfin“.",
            "label": "–", "tone": "neutral",
        },
        {
            "title": "Jellyfin 10.10.7",
            "subtitle": "jf · Heimkino · 51 Wiedergaben (1 transkodiert) · 482 Filme, 37 Serien, 1.296 Folgen, 318 Alben",
            "label": "51 laufen", "tone": "good",
        },
    ]
    assert widget["meta"] == {"connections": 1, "playing": 51, "transcoding": 1}


@pytest.mark.asyncio
async def test_widget_with_many_connections_stays_within_ten_rows(client, db_session, test_settings):
    headers, _ = await _enable(client, db_session, test_settings)
    await _configure(client, headers, *[_connection(f"jf{i}") for i in range(7)])
    rows = (await _widget(client, headers))["data"]
    assert len(rows) == jf_widgets.MAX_ROWS
    assert [r["title"] for r in rows[:2]] == ["Der Beispielfilm (2019)", "Die Beispielserie S02E05 · Der Besuch"]
    assert rows[2]["title"] == "… und 12 weitere Wiedergaben"
    assert [r["subtitle"].split(" · ")[0] for r in rows[3:]] == [f"jf{i}" for i in range(7)]

    await _configure(client, headers, *[_connection(f"jf{i}") for i in range(11)])
    rows = (await _widget(client, headers))["data"]
    assert len(rows) == jf_widgets.MAX_ROWS and rows[-1]["title"] == "… und 2 weitere Zeilen"
    assert not any(r["tone"] == "good" and r["label"] == "läuft" for r in rows), "bei so vielen gibt es nur die Zusammenfassungen"


@pytest.mark.asyncio
async def test_new_media_are_cut_to_twelve(client, db_session, test_settings):
    headers, fake = await _enable(client, db_session, test_settings)
    await _configure(client, headers, _connection())
    fake.latest = {"Items": [{"Name": f"Film {i}", "Type": "Movie"} for i in range(25)]}
    connection = _only(await _overview(client, headers))
    assert [i["title"] for i in connection["latest"]] == [f"Film {i}" for i in range(12)]


@pytest.mark.asyncio
async def test_latest_combines_multiple_libraries_with_movies_series_and_music(client, db_session, test_settings):
    headers, fake = await _enable(client, db_session, test_settings)
    await _configure(client, headers, _connection())
    fake.users = [
        {"Id": "u-kids", "Name": "kind", "Policy": {"IsAdministrator": False, "IsDisabled": False, "EnableAllFolders": False}},
        {
            "Id": "u-admin",
            "Name": "admin",
            "Policy": {"IsAdministrator": True, "IsDisabled": False, "EnableAllFolders": True},
            "Configuration": {"HidePlayedInLatest": False},
        },
    ]
    fake.media_folders = {
        "Items": [
            {"Id": "lib-movies", "Name": "Filme", "CollectionType": "movies"},
            {"Id": "lib-tv", "Name": "Serien", "CollectionType": "tvshows"},
            {"Id": "lib-music", "Name": "Musik", "CollectionType": "music"},
            {"Id": "lib-boxsets", "Name": "Sammlungen", "CollectionType": "boxsets"},
        ]
    }
    # Ohne Bibliotheksabfrage würde `/Items` hier nur einen einzelnen Eintrag liefern.
    fake.latest = {
        "Items": [{"Id": "m-old", "Name": "Einzelner Film", "Type": "Movie", "DateCreated": "2026-10-10T10:00:00Z"}]
    }
    fake.latest_by_parent = {
        "lib-movies": [
            {"Id": "m1", "Name": "Neuer Film", "Type": "Movie", "ProductionYear": 2025, "DateCreated": "2026-10-12T10:00:00Z"},
            {"Id": "m2", "Name": "Zweiter Film", "Type": "Movie", "ProductionYear": 2024, "DateCreated": "2026-10-11T09:00:00Z"},
        ],
        "lib-tv": [
            *[
                {
                    "Id": f"s1-e{i}", "Name": f"Teil {i}", "Type": "Episode", "SeriesId": "s1",
                    "SeriesName": "Die Beispielserie", "DateCreated": f"2026-10-12T12:00:0{i}Z",
                }
                for i in range(1, 5)
            ],
            {
                "Id": "e1",
                "Name": "Teil 2",
                "Type": "Episode",
                "SeriesId": "s2",
                "SeriesName": "Noch eine Serie",
                "ParentIndexNumber": 1,
                "IndexNumber": 2,
                "DateCreated": "2026-10-11T20:00:00Z",
            },
            {
                "Id": "e2",
                "Name": "Teil 1",
                "Type": "Episode",
                "SeriesId": "s2",
                "SeriesName": "Noch eine Serie",
                "ParentIndexNumber": 1,
                "IndexNumber": 1,
                "DateCreated": "2026-10-11T19:00:00Z",
            },
            {
                "Id": "e3",
                "Name": "Auftakt",
                "Type": "Episode",
                "SeriesId": "s3",
                "SeriesName": "Einzelserie",
                "ParentIndexNumber": 1,
                "IndexNumber": 1,
                "DateCreated": "2026-10-11T15:00:00Z",
            },
        ],
        "lib-music": [
            {"Id": "a1-t1", "Name": "Hinweg", "Type": "Audio", "Album": "Nachtfahrt", "AlbumId": "a1",
             "AlbumArtist": "Die Band", "DateCreated": "2026-10-12T11:00:00Z"},
            {"Id": "a1-t2", "Name": "Rückweg", "Type": "Audio", "Album": "Nachtfahrt", "AlbumId": "a1",
             "AlbumArtist": "Die Band", "DateCreated": "2026-10-12T10:30:00Z"},
            {"Id": "t1", "Name": "Morgenlicht", "Type": "Audio", "Artists": ["Künstlerin"], "DateCreated": "2026-10-11T12:00:00Z"},
        ],
    }

    connection = _only(await _overview(client, headers))
    assert connection["state"] == "ok" and connection["problems"] == []
    assert [(i["kind"], i["title"], i["series"], i["artist"], i["year"]) for i in connection["latest"]] == [
        ("other", "Die Beispielserie (4 Folgen)", None, None, None),
        ("audio", "Nachtfahrt", None, "Die Band", None),
        ("movie", "Neuer Film", None, None, 2025),
        ("other", "Noch eine Serie (2 Folgen)", None, None, None),
        ("episode", "Auftakt", "Einzelserie", None, None),
        ("audio", "Morgenlicht", None, "Künstlerin", None),
        ("movie", "Zweiter Film", None, None, 2024),
    ]
    latest_reqs = [r for r in fake.requests if r.url.path == "/Items/Latest"]
    assert {r.url.params["ParentId"] for r in latest_reqs} == {"lib-movies", "lib-tv", "lib-music"}
    assert all(r.url.params["userId"] == "u-admin" for r in latest_reqs)
    assert all(r.url.params["GroupItems"] == "false" and r.url.params["Limit"] == "50" for r in latest_reqs)


@pytest.mark.asyncio
async def test_latest_falls_back_to_user_latest_route_and_items_on_404(client, db_session, test_settings):
    headers, fake = await _enable(client, db_session, test_settings)
    fake.show_played()
    await _configure(client, headers, _connection())
    fake.overrides["/Items/Latest"] = lambda r: httpx.Response(404, text="Not Found")

    connection = _only(await _overview(client, headers))
    assert [i["title"] for i in connection["latest"]] == [
        "Der zweite Beispielfilm", "Die Beispielserie (2 Folgen)", "Pilot", "Ein alter Beispielfilm",
    ]
    legacy = [r for r in fake.requests if r.url.path == "/Users/3c4d5e6f708192a3b4c5d6e7f8091a2b/Items/Latest"]
    assert {r.url.params["ParentId"] for r in legacy} == {"lib-movies", "lib-tv"}
    assert all(r.url.params["GroupItems"] == "false" and r.url.params["Limit"] == "50" for r in legacy)

    fake.requests.clear()
    fake.overrides[legacy[0].url.path] = lambda r: httpx.Response(404)
    _service().clear()
    connection = _only(await _overview(client, headers))
    assert connection["problems"] == []
    assert [i["title"] for i in connection["latest"]] == [
        "Der zweite Beispielfilm", "Die Beispielserie (2 Folgen)", "Pilot", "Ein alter Beispielfilm",
    ]
    assert {r.url.params.get("ParentId") for r in fake.requests if r.url.path == "/Items"} == {
        "lib-movies", "lib-tv",
    }

    # Ohne `/Users` und `/Library/MediaFolders` greift `/Items` als Rückfall und gruppiert weiterhin.
    fake.requests.clear()
    fake.overrides.clear()
    fake.overrides["/Users"] = lambda r: httpx.Response(404, text="Not Found")
    fake.overrides["/Library/MediaFolders"] = lambda r: httpx.Response(404, text="Not Found")
    _service().clear()
    connection = _only(await _overview(client, headers))
    assert [i["title"] for i in connection["latest"]] == [
        "Der zweite Beispielfilm", "Die Beispielserie (2 Folgen)", "Pilot", "Ein alter Beispielfilm",
    ]
    items_req = next(r for r in fake.requests if r.url.path == "/Items")
    assert (items_req.url.params["SortBy"], items_req.url.params["SortOrder"]) == ("DateCreated", "Descending")
    assert items_req.url.params["ExcludeLocationTypes"] == "Virtual"
    assert "Audio" in items_req.url.params["IncludeItemTypes"]


@pytest.mark.asyncio
async def test_latest_deduplicates_across_libraries_and_groups_music_tracks(client, db_session, test_settings):
    headers, fake = await _enable(client, db_session, test_settings)
    await _configure(client, headers, _connection())
    fake.latest_by_parent = {
        "lib-movies": [
            {"Id": "dup-1", "Name": "Doppelter Film", "Type": "Movie", "DateCreated": "2026-10-12T08:00:00Z"},
            {"Id": "tr-1", "Name": "Lied 1", "Type": "Audio", "Album": "Live", "AlbumId": "alb-1", "Artists": ["Band"], "DateCreated": "2026-10-12T09:00:00Z"},
            {"Id": "tr-2", "Name": "Lied 2", "Type": "Audio", "Album": "Live", "AlbumId": "alb-1", "Artists": ["Band"], "DateCreated": "2026-10-12T09:05:00Z"},
        ],
        "lib-tv": [
            {"Id": "dup-1", "Name": "Doppelter Film", "Type": "Movie", "DateCreated": "2026-10-12T10:00:00Z"},
        ],
    }
    connection = _only(await _overview(client, headers))
    assert [(i["title"], i["kind"], i["artist"], i["added_at"]) for i in connection["latest"]] == [
        ("Doppelter Film", "movie", None, "2026-10-12T10:00:00Z"),
        ("Live", "audio", "Band", "2026-10-12T09:05:00Z"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/Users", "/Library/MediaFolders"])
@pytest.mark.parametrize("status", [403, 404, 500, 200])
async def test_failed_latest_discovery_keeps_the_available_ids(client, db_session, test_settings, path, status):
    headers, fake = await _enable(client, db_session, test_settings)
    fake.show_played()
    await _configure(client, headers, _connection())
    fake.overrides[path] = lambda request: httpx.Response(status, content=b"kein JSON")
    connection = _only(await _overview(client, headers))
    assert connection["state"] == "ok" and connection["problems"] == []
    assert connection["playback_count"] == 2 and connection["counts"]["movies"] == 482
    assert connection["latest"][0]["title"] == "Der zweite Beispielfilm"
    if path == "/Users":
        assert {r.url.params.get("ParentId") for r in fake.requests if r.url.path == "/Items"} == {
            "lib-movies", "lib-tv",
        }
    else:
        latest = [r for r in fake.requests if r.url.path == "/Items/Latest"]
        assert len(latest) == 1
        assert latest[0].url.params["userId"] == fake.users[0]["Id"]
        assert "ParentId" not in latest[0].url.params
        assert "/Items" not in fake.paths()


@pytest.mark.asyncio
async def test_latest_discovery_leaves_time_for_the_media_queries(monkeypatch):
    fake = FakeJellyfin()
    monkeypatch.setattr(sys.modules[jf_client.JellyfinClient.__module__], "MEDIA_TIMEOUT_S", 0.3)
    closed = asyncio.Event()

    async def users(request):
        try:
            await asyncio.Future()
        finally:
            closed.set()

    fake.overrides["/Users"] = users
    jellyfin = jf_client.JellyfinClient(_Http(fake.handler), name="jf", base_url=BASE, api_key=KEY)
    assert (await jellyfin.latest())[0].title == "Der zweite Beispielfilm"
    assert closed.is_set()
    assert {r.url.params.get("ParentId") for r in fake.requests if r.url.path == "/Items"} == {
        "lib-movies", "lib-tv",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("empty", [False, True])
async def test_latest_prefers_an_enabled_user_who_shows_played_items(empty):
    fake = FakeJellyfin()
    fake.media_folders = {"Items": [{"Id": "lib-movies"}]}
    fake.users = [
        {"Id": "admin", "Policy": {"IsAdministrator": True, "EnableAllFolders": True},
         "Configuration": {"HidePlayedInLatest": True}},
        {"Id": "disabled", "Policy": {"IsAdministrator": True, "IsDisabled": True, "EnableAllFolders": True},
         "Configuration": {"HidePlayedInLatest": False}},
        {"Id": "viewer", "Policy": {"EnableAllFolders": True},
         "Configuration": {"HidePlayedInLatest": False}},
    ]

    def latest(request):
        if request.url.params["userId"] == "viewer" and not empty:
            return httpx.Response(200, json=[{"Name": "Vom Konto sichtbar"}])
        return httpx.Response(200, json=[])

    fake.overrides["/Items/Latest"] = latest
    jellyfin = jf_client.JellyfinClient(_Http(fake.handler), name="jf", base_url=BASE, api_key=KEY)
    expected = ["Der zweite Beispielfilm", "Ein alter Beispielfilm"] if empty else ["Vom Konto sichtbar"]
    assert [item.title for item in await jellyfin.latest()] == expected
    assert [r.url.params["userId"] for r in fake.requests if r.url.path == "/Items/Latest"] == ["viewer"]


@pytest.mark.asyncio
@pytest.mark.parametrize("configuration", [{"HidePlayedInLatest": True}, {}])
async def test_latest_includes_played_titles(configuration):
    fake = FakeJellyfin()
    fake.users[0]["Configuration"] = configuration
    fake.media_folders = {"Items": [{"Id": "lib-movies"}]}
    played = {"Name": "Neuer, abgespielter Film", "Type": "Movie", "DateCreated": "2026-10-13T00:00:00Z"}
    unplayed = {"Name": "Älterer Film", "Type": "Movie", "DateCreated": "2026-10-12T00:00:00Z"}
    fake.latest_by_parent = {"lib-movies": [played, unplayed]}
    fake.overrides["/Items/Latest"] = lambda request: httpx.Response(200, json=[unplayed])

    jellyfin = jf_client.JellyfinClient(_Http(fake.handler), name="jf", base_url=BASE, api_key=KEY)
    items, error = await jellyfin.latest_section()
    assert error is None
    assert items is not None
    assert [item.title for item in items] == [played["Name"], unplayed["Name"]]
    assert "/Items/Latest" not in fake.paths()


@pytest.mark.asyncio
async def test_latest_shows_new_movies_instead_of_box_sets_on_jellyfin_12():
    fake = FakeJellyfin()
    fake.info["Version"] = "12.4"
    movies = [
        {"Id": "new", "Name": "Adler Drei", "Type": "Movie", "DateCreated": "2026-12-27T20:57:43Z"},
        {"Id": "single", "Name": "Einzelfilm", "Type": "Movie", "DateCreated": "2026-12-27T20:57:42Z"},
    ]
    for i in range(12):
        movies.append({"Id": f"old{i}", "Name": f"Film {i}", "Type": "Movie", "DateCreated": "2025-01-01T00:00:00Z"})
        fake.box_sets[f"old{i}"] = {
            "Id": f"set{i}", "Name": f"Filmreihe {i}", "Type": "BoxSet", "DateCreated": "2026-12-28T00:56:44Z",
        }
    fake.box_sets["new"] = fake.box_sets["old0"]
    fake.latest_by_parent = {"lib-movies": movies}

    jellyfin = jf_client.JellyfinClient(_Http(fake.handler), name="jf", base_url=BASE, api_key=KEY)
    items = await jellyfin.latest()
    assert [item.title for item in items[:2]] == ["Adler Drei", "Einzelfilm"]
    assert items[0].added_at.isoformat() == "2026-12-27T20:57:43+00:00"
    assert len(items) == 12
    assert all(item.kind == "movie" for item in items)
    assert "/Items/Latest" not in fake.paths()
    assert all(r.url.params["CollapseBoxSetItems"] == "false" for r in fake.requests if r.url.path == "/Items")


@pytest.mark.asyncio
async def test_latest_sends_the_collapse_parameter_to_jellyfin_10_11_and_lists_what_it_returns():
    fake = FakeJellyfin()
    fake.info["Version"] = "10.11.11"
    fake.media_folders = {"Items": [{"Id": "lib-movies"}]}
    template = [item for item in fake.latest["Items"] if item["Type"] == "Movie"]

    jellyfin = jf_client.JellyfinClient(_Http(fake.handler), name="jf", base_url=BASE, api_key=KEY)
    items = await jellyfin.latest()
    assert [r.url.params["CollapseBoxSetItems"] for r in fake.requests if r.url.path == "/Items"] == ["false"]
    assert [(item.title, item.year, item.added_at.isoformat()[:19]) for item in items] == [
        (movie["Name"], movie["ProductionYear"], movie["DateCreated"][:19]) for movie in template
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("older", [0, 12])
async def test_latest_finds_the_new_movie_behind_a_box_set(legacy, older):
    fake = FakeJellyfin()
    fake.info["Version"] = "12.4"
    fake.show_played()
    fake.media_folders = {"Items": [{"Id": "lib-movies"}]}
    box_set = {"Id": "set", "Name": "Adler Filmreihe", "Type": "BoxSet", "DateCreated": "2026-12-28T00:56:44Z"}
    single = {"Id": "single", "Name": "Einzelfilm", "Type": "Movie", "DateCreated": "2025-03-02T00:00:00Z"}
    films = [{"Id": f"old{i}", "Name": f"Film {i}", "Type": "Movie", "DateCreated": "2025-01-01T00:00:00Z"} for i in range(12)]
    fake.box_sets["new"] = box_set
    fake.latest_by_parent = {"lib-movies": [
        {"Id": "new", "Name": "Adler Drei", "Type": "Movie", "DateCreated": "2026-12-27T20:57:43Z"},
        single,
        *films,
    ]}
    routes = ["/Items/Latest"]
    if legacy:
        fake.overrides["/Items/Latest"] = lambda request: httpx.Response(404)
        routes.append(f"/Users/{fake.users[0]['Id']}/Items/Latest")
    fake.overrides[routes[-1]] = lambda request: httpx.Response(200, json=[box_set, single, *films[:older]])

    jellyfin = jf_client.JellyfinClient(_Http(fake.handler), name="jf", base_url=BASE, api_key=KEY)
    items, error = await jellyfin.latest_section()
    assert error is None
    assert items is not None
    assert [item.title for item in items] == ["Adler Drei", "Einzelfilm", *(f"Film {i}" for i in range(10))]
    assert fake.paths()[2:] == [*routes, "/Items"]


@pytest.mark.asyncio
async def test_latest_finds_hidden_movie_after_a_full_page_of_episodes():
    fake = FakeJellyfin()
    fake.show_played()
    fake.media_folders = {"Items": [{"Id": "lib-mixed"}]}
    episodes = [
        {
            "Id": f"e{i}", "Name": f"Folge {i}", "Type": "Episode", "SeriesId": "s1",
            "SeriesName": "Serie", "DateCreated": "2026-12-28T00:00:00Z",
        }
        for i in range(50)
    ]
    movie = {"Id": "new", "Name": "Adler Drei", "Type": "Movie", "DateCreated": "2026-12-27T00:00:00Z"}
    older = [
        {"Id": f"old{i}", "Name": f"Film {i}", "Type": "Movie", "DateCreated": "2025-01-01T00:00:00Z"}
        for i in range(12)
    ]
    fake.latest_by_parent = {"lib-mixed": [*episodes, movie, *older]}
    box_set = {"Id": "set", "Name": "Adler Filmreihe", "Type": "BoxSet"}
    fake.overrides["/Items/Latest"] = lambda request: httpx.Response(200, json=[box_set, *older])

    jellyfin = jf_client.JellyfinClient(_Http(fake.handler), name="jf", base_url=BASE, api_key=KEY)
    items, error = await jellyfin.latest_section()
    assert error is None
    assert items is not None
    assert [item.title for item in items[:2]] == ["Serie (50 Folgen)", "Adler Drei"]
    assert any(r.url.params.get("StartIndex") == "50" for r in fake.requests if r.url.path == "/Items")


@pytest.mark.asyncio
async def test_latest_asks_items_only_for_the_library_with_a_box_set():
    fake = FakeJellyfin()
    fake.show_played()
    fake.latest_by_parent = {
        "lib-movies": [
            {"Id": "set", "Name": "Adler Filmreihe", "Type": "BoxSet", "DateCreated": "2026-12-28T00:56:44Z"},
            {"Id": "single", "Name": "Einzelfilm", "Type": "Movie", "DateCreated": "2025-03-02T00:00:00Z"},
        ],
        "lib-tv": [{"Id": "pilot", "Name": "Pilot", "Type": "Episode", "DateCreated": "2025-03-01T00:00:00Z"}],
    }
    jellyfin = jf_client.JellyfinClient(_Http(fake.handler), name="jf", base_url=BASE, api_key=KEY)
    assert [item.title for item in await jellyfin.latest()] == ["Einzelfilm", "Pilot"]
    assert [r.url.params["ParentId"] for r in fake.requests if r.url.path == "/Items"] == ["lib-movies"]


@pytest.mark.asyncio
@pytest.mark.parametrize("with_user", [False, True])
async def test_latest_ignores_box_sets_on_both_routes(with_user):
    fake = FakeJellyfin()
    if with_user:
        fake.show_played()
    fake.latest_by_parent = {"lib-movies": [
        {"Id": "set", "Name": "Adler", "Type": "BoxSet", "DateCreated": "2026-12-28T00:56:44Z"},
        {"Id": "film", "Name": "Adler Drei", "Type": "Movie", "DateCreated": "2026-12-27T20:57:43Z"},
    ]}
    jellyfin = jf_client.JellyfinClient(_Http(fake.handler), name="jf", base_url=BASE, api_key=KEY)
    assert [item.title for item in await jellyfin.latest()] == ["Adler Drei"]
    assert ("/Items/Latest" if with_user else "/Items") in fake.paths()


@pytest.mark.asyncio
@pytest.mark.parametrize("restriction", [
    {"MaxParentalRating": 0}, {"BlockedTags": ["grusel"]},
    {"AllowedTags": ["familie"]}, {"BlockUnratedItems": ["Movie"]},
])
async def test_latest_skips_restricted_accounts(restriction):
    fake = FakeJellyfin()
    fake.show_played()
    fake.users[0]["Policy"].update(restriction)
    fake.media_folders = {"Items": [{"Id": "lib-movies"}]}
    movie = {"Name": "Neuer Film", "Type": "Movie", "DateCreated": "2026-10-13T00:00:00Z"}
    older = {"Name": "Älterer Film", "Type": "Movie", "DateCreated": "2026-10-12T00:00:00Z"}
    fake.latest_by_parent = {"lib-movies": [movie, older]}
    fake.overrides["/Items/Latest"] = lambda request: httpx.Response(200, json=[older])

    jellyfin = jf_client.JellyfinClient(_Http(fake.handler), name="jf", base_url=BASE, api_key=KEY)
    items, error = await jellyfin.latest_section()
    assert error is None
    assert items is not None
    assert [item.title for item in items] == ["Neuer Film", "Älterer Film"]
    assert "/Items/Latest" not in fake.paths()


@pytest.mark.asyncio
@pytest.mark.parametrize("latest_status, latest_only", [(200, False), (200, True), (404, False)])
async def test_latest_reads_past_a_page_full_of_episodes(latest_status, latest_only):
    fake = FakeJellyfin()
    fake.show_played()
    fake.media_folders = {"Items": [{"Id": "lib-tv"}]}
    entries = [
        {"Id": f"e{i}", "Name": f"Folge {i}", "Type": "Episode", "SeriesId": "s1", "SeriesName": "Serie"}
        for i in range(50)
    ] + [{"Id": "older", "Name": "Anderer Titel", "Type": "Movie"}]
    latest_entries = entries[:50]
    if latest_only:
        latest_entries[-1] = {"Id": "latest-only", "Name": "Neuer Film", "Type": "Movie", "DateCreated": "2026-10-13T00:00:00Z"}

    def latest(request):
        if latest_status == 404:
            return httpx.Response(404)
        return httpx.Response(200, json=latest_entries[:int(request.url.params["Limit"])])

    def items(request):
        start = int(request.url.params.get("StartIndex", 0))
        limit = int(request.url.params["Limit"])
        return httpx.Response(200, json={"Items": entries[start:start + limit]})

    fake.overrides["/Items/Latest"] = latest
    fake.overrides[f"/Users/{fake.users[0]['Id']}/Items/Latest"] = latest
    fake.overrides["/Items"] = items
    jellyfin = jf_client.JellyfinClient(_Http(fake.handler), name="jf", base_url=BASE, api_key=KEY)
    expected = ["Serie (50 Folgen)", "Anderer Titel"]
    if latest_only:
        expected.insert(0, "Neuer Film")
    assert [item.title for item in await jellyfin.latest()] == expected
    assert any(r.url.params.get("StartIndex") == "50" for r in fake.requests if r.url.path == "/Items")


@pytest.mark.asyncio
@pytest.mark.parametrize("with_user", [True, False])
async def test_latest_queries_all_libraries_before_backfill(monkeypatch, with_user):
    fake = FakeJellyfin()
    fake.show_played()
    parents = [f"lib-{i}" for i in range(7)]
    fake.media_folders = {"Items": [{"Id": parent} for parent in parents]}
    monkeypatch.setattr(sys.modules[jf_client.JellyfinClient.__module__], "MEDIA_TIMEOUT_S", 0.5)
    first_requests: set[str] = set()
    backfill_requests: list[str] = []
    backfill_started = asyncio.Event()
    if not with_user:
        fake.overrides["/Users"] = lambda request: httpx.Response(404)

    async def first_page(request):
        parent = request.url.params["ParentId"]
        first_requests.add(parent)
        if parent == parents[-1]:
            await backfill_started.wait()
            return [{"Id": "movie", "Name": "Film aus der siebten Bibliothek", "Type": "Movie"}]
        return [
            {"Id": f"{parent}-{i}", "Name": f"Folge {i}", "Type": "Episode", "SeriesId": parent, "SeriesName": parent}
            for i in range(50)
        ]

    async def items(request):
        if with_user or "StartIndex" in request.url.params:
            assert first_requests == set(parents)
            parent = request.url.params["ParentId"]
            backfill_requests.append(parent)
            backfill_started.set()
            return httpx.Response(200, json={"Items": [
                {"Id": f"{parent}-50", "Name": "Folge 50", "Type": "Episode", "SeriesId": parent, "SeriesName": parent}
            ]})
        return httpx.Response(200, json={"Items": await first_page(request)})

    async def latest(request):
        return httpx.Response(200, json=await first_page(request))

    fake.overrides["/Items/Latest"] = latest
    fake.overrides["/Items"] = items
    jellyfin = jf_client.JellyfinClient(_Http(fake.handler), name="jf", base_url=BASE, api_key=KEY)
    results, error = await jellyfin.latest_section()
    assert results is not None
    assert "Film aus der siebten Bibliothek" in [item.title for item in results]
    assert error is None
    assert set(backfill_requests) == set(parents[:-1])
    assert len(backfill_requests) == 6


@pytest.mark.asyncio
async def test_empty_latest_queues_items_behind_waiting_libraries():
    fake = FakeJellyfin()
    fake.show_played()
    parents = [f"lib-{i}" for i in range(7)]
    fake.media_folders = {"Items": [{"Id": parent} for parent in parents]}
    fallback_started = asyncio.Event()

    async def latest(request):
        if request.url.params["ParentId"] != parents[-1]:
            return httpx.Response(200, json=[])
        await fallback_started.wait()
        return httpx.Response(200, json=[{"Id": "movie", "Name": "Neuer Film", "Type": "Movie"}])

    async def items(request):
        fallback_started.set()
        return httpx.Response(200, json={"Items": []})

    fake.overrides.update({"/Items/Latest": latest, "/Items": items})
    jellyfin = jf_client.JellyfinClient(_Http(fake.handler), name="jf", base_url=BASE, api_key=KEY)
    results, error = await jellyfin.latest_section(deadline=asyncio.get_running_loop().time() + 1)

    media_requests = [(r.url.path, r.url.params["ParentId"]) for r in fake.requests if "ParentId" in r.url.params]
    assert media_requests[:len(parents)] == [("/Items/Latest", parent) for parent in parents]
    assert [parent for path, parent in media_requests if path == "/Items"] == parents[:-1]
    assert error is None
    assert results is not None and [item.title for item in results] == ["Neuer Film"]


@pytest.mark.asyncio
async def test_legacy_latest_queues_behind_waiting_libraries():
    fake = FakeJellyfin()
    fake.show_played()
    parents = [f"lib-{i}" for i in range(7)]
    fake.media_folders = {"Items": [{"Id": parent} for parent in parents]}
    legacy_path = f"/Users/{fake.users[0]['Id']}/Items/Latest"
    last_library_started = asyncio.Event()

    def latest(request):
        if request.url.params["ParentId"] != parents[-1]:
            return httpx.Response(404)
        last_library_started.set()
        return httpx.Response(200, json=[{"Id": "movie", "Name": "Neuer Film", "Type": "Movie"}])

    async def legacy(request):
        await last_library_started.wait()
        return httpx.Response(200, json=[{"Id": "older", "Name": "Älterer Film", "Type": "Movie"}])

    fake.overrides.update({"/Items/Latest": latest, legacy_path: legacy})
    jellyfin = jf_client.JellyfinClient(_Http(fake.handler), name="jf", base_url=BASE, api_key=KEY)
    results, error = await jellyfin.latest_section(deadline=asyncio.get_running_loop().time() + 1)

    media_requests = [(r.url.path, r.url.params["ParentId"]) for r in fake.requests if "ParentId" in r.url.params]
    assert media_requests[:len(parents)] == [("/Items/Latest", parent) for parent in parents]
    assert [parent for path, parent in media_requests if path == legacy_path] == parents[:-1]
    assert error is None
    assert results is not None and "Neuer Film" in {item.title for item in results}


@pytest.mark.parametrize(("kind", "id_field", "name_field", "group_title"), [
    ("Episode", "SeriesId", "SeriesName", "Serie (2 Folgen)"),
    ("Audio", "AlbumId", "Album", "Serie"),
])
def test_latest_groups_by_id_even_when_a_name_is_missing(kind, id_field, name_field, group_title):
    first = parse.parse_latest_entries([
        {"Name": "Eins", "Type": kind, id_field: "g1"},
        {"Name": "Drei", "Type": kind, name_field: "Gleichnamig"},
    ])
    second = parse.parse_latest_entries([
        {"Name": "Zwei", "Type": kind, id_field: "g1", name_field: "Serie"},
        {"Name": "Vier", "Type": kind, name_field: "Gleichnamig"},
    ])
    assert first is not None and second is not None
    assert [item.title for item in parse.merge_latest([first, second], limit=12)] == [group_title, "Drei", "Vier"]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["http", "timeout"])
async def test_latest_keeps_completed_libraries_and_waits_for_cleanup(client, db_session, test_settings, monkeypatch, failure):
    headers, fake = await _enable(client, db_session, test_settings)
    fake.show_played()
    await _configure(client, headers, _connection())
    monkeypatch.setattr(sys.modules[jf_client.JellyfinClient.__module__], "MEDIA_TIMEOUT_S", 0.2, raising=False)
    monkeypatch.setattr(sys.modules[type(_service()).__module__], "CONNECTION_TIMEOUT_S", 1.0)
    failed = asyncio.Event()
    closed = asyncio.Event()

    async def latest(request):
        if request.url.params["ParentId"] == "lib-tv":
            failed.set()
            if failure == "http":
                return httpx.Response(500)
            try:
                await asyncio.Future()
            finally:
                closed.set()
        await failed.wait()
        if failure == "http":
            await asyncio.sleep(0.02)
            closed.set()
        return httpx.Response(200, json=fake._latest_reply(request))

    fake.overrides["/Items/Latest"] = latest
    connection = _only(await _overview(client, headers))
    assert closed.is_set()
    assert connection["state"] == "ok" and connection["playback_count"] == 2
    assert connection["counts"]["movies"] == 482
    assert [item["title"] for item in connection["latest"]] == ["Der zweite Beispielfilm", "Ein alter Beispielfilm"]
    assert len(connection["problems"]) == 1
    assert ("HTTP 500" if failure == "http" else "Zeitüberschreitung") in connection["problems"][0]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [200, 500])
async def test_empty_latest_section_requires_every_library_to_succeed(client, db_session, test_settings, status):
    headers, fake = await _enable(client, db_session, test_settings)
    fake.show_played()
    await _configure(client, headers, _connection())
    fake.latest_by_parent = {}

    def latest(request):
        return httpx.Response(status if request.url.params["ParentId"] == "lib-tv" else 200, json=[])

    fake.overrides["/Items/Latest"] = latest
    connection = _only(await _overview(client, headers))
    assert connection["state"] == "ok" and connection["counts"]["movies"] == 482
    if status == 500:
        assert connection["latest"] is None
        assert len(connection["problems"]) == 1 and "1 von 2 Bibliotheken gelesen" in connection["problems"][0]
    else:
        assert connection["latest"] == [] and connection["problems"] == []


@pytest.mark.asyncio
async def test_latest_ranks_old_series_by_its_newest_episode(client, db_session, test_settings):
    headers, fake = await _enable(client, db_session, test_settings)
    fake.show_played()
    await _configure(client, headers, _connection())
    fake.latest_by_parent = {
        "lib-movies": [
            {"Name": f"Film {i}", "Type": "Movie", "DateCreated": "2026-10-11T00:00:00Z"}
            for i in range(12)
        ],
    }

    def latest(request):
        if request.url.params["ParentId"] == "lib-movies":
            return httpx.Response(200, json=fake._latest_reply(request))
        if request.url.params["GroupItems"] == "true":
            return httpx.Response(200, json=[
                {"Id": "s1", "Name": "Serie", "Type": "Series", "ChildCount": 2, "DateCreated": "2020-01-01T00:00:00Z"},
            ])
        return httpx.Response(200, json=[
            {"Id": "e1", "Name": "Teil 2", "Type": "Episode", "SeriesId": "s1", "SeriesName": "Serie",
             "DateCreated": "2026-10-12T00:00:00Z"},
            {"Id": "e2", "Name": "Teil 1", "Type": "Episode", "SeriesId": "s1", "SeriesName": "Serie",
             "DateCreated": "2026-10-10T00:00:00Z"},
        ])

    fake.overrides["/Items/Latest"] = latest
    connection = _only(await _overview(client, headers))
    assert (connection["latest"][0]["title"], connection["latest"][0]["added_at"]) == ("Serie (2 Folgen)", "2026-10-12T00:00:00Z")


@pytest.mark.asyncio
async def test_invalid_child_count_keeps_the_overview_available(client, db_session, test_settings):
    headers, fake = await _enable(client, db_session, test_settings)
    await _configure(client, headers, _connection())
    fake.latest_by_parent = {"lib-tv": [{"Name": "Serie", "Type": "Series", "ChildCount": 10**400}]}
    connection = _only(await _overview(client, headers))
    assert connection["state"] == "ok" and connection["playback_count"] == 2
    assert connection["counts"]["movies"] == 482
    assert [item["title"] for item in connection["latest"]] == ["Serie"]


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [False, True])
async def test_latest_excludes_virtual_episodes(client, db_session, test_settings, legacy):
    headers, fake = await _enable(client, db_session, test_settings)
    fake.show_played()
    await _configure(client, headers, _connection())
    if legacy:
        fake.overrides["/Items/Latest"] = lambda request: httpx.Response(404)
    fake.latest_by_parent = {
        "lib-tv": [
            {"Id": "e1", "Name": "Echte Folge", "Type": "Episode", "SeriesId": "s1", "SeriesName": "Serie"},
            {"Id": "e2", "Name": "Platzhalter", "Type": "Episode", "SeriesId": "s1", "SeriesName": "Serie",
             "LocationType": "Virtual"},
        ],
    }
    connection = _only(await _overview(client, headers))
    assert [item["title"] for item in connection["latest"]] == ["Echte Folge"]


@pytest.mark.asyncio
async def test_latest_limits_each_library_response_and_the_number_of_parsed_items(monkeypatch):
    calls = 0
    make_entry = parse._latest_entry

    def count_entry(item):
        nonlocal calls
        calls += 1
        return make_entry(item)

    monkeypatch.setattr(sys.modules[make_entry.__module__], "_latest_entry", count_entry)
    fake = FakeJellyfin()
    fake.show_played()

    def latest(request):
        if request.url.params["ParentId"] == "lib-movies":
            return httpx.Response(200, json=[{"Name": "Zu große Antwort", "Unused": "x" * (512 * 1024)}])
        return httpx.Response(200, json=[{"Name": f"Folge {i}"} for i in range(150)])

    fake.overrides["/Items/Latest"] = latest
    jellyfin = jf_client.JellyfinClient(_Http(fake.handler), name="jf", base_url=BASE, api_key=KEY)
    assert [item.title for item in await jellyfin.latest()] == [f"Folge {i}" for i in range(12)]
    assert calls == 50


@pytest.mark.asyncio
@pytest.mark.parametrize("with_user", [True, False])
async def test_latest_retries_an_oversized_page_and_continues_at_the_next_item(with_user):
    fake = FakeJellyfin()
    fake.show_played()
    fake.media_folders = {"Items": [{"Id": "lib-tv"}]}
    if not with_user:
        fake.users = []
    entries = [
        {"Id": f"e{i}", "Name": f"Folge {i}", "Type": "Episode", "SeriesId": "s1", "SeriesName": "Serie",
         "Unused": "x" * (10 * 1024)}
        for i in range(30)
    ] + [{"Id": "movie", "Name": "Film auf der nächsten Seite", "Type": "Movie"}]
    fake.latest_by_parent = {"lib-tv": entries}

    jellyfin = jf_client.JellyfinClient(_Http(fake.handler), name="jf", base_url=BASE, api_key=KEY)
    items, error = await jellyfin.latest_section()
    assert error is None
    assert items is not None
    assert [item.title for item in items] == ["Serie (30 Folgen)", "Film auf der nächsten Seite"]
    first_path = "/Items/Latest" if with_user else "/Items"
    assert [r.url.params["Limit"] for r in fake.requests if r.url.path == first_path][:2] == ["50", "25"]
    assert any(r.url.params.get("StartIndex") == "25" for r in fake.requests if r.url.path == "/Items")


@pytest.mark.asyncio
async def test_empty_latest_retry_uses_the_items_fallback():
    fake = FakeJellyfin()
    fake.show_played()
    fake.media_folders = {"Items": [{"Id": "lib-movies"}]}
    fake.latest_by_parent = {"lib-movies": [{"Id": "movie", "Name": "Film", "Type": "Movie"}]}

    def latest(request):
        if request.url.params["Limit"] == "50":
            return httpx.Response(200, json=[{"Name": "Film", "Unused": "x" * (512 * 1024)}])
        return httpx.Response(200, json=[])

    fake.overrides["/Items/Latest"] = latest
    jellyfin = jf_client.JellyfinClient(_Http(fake.handler), name="jf", base_url=BASE, api_key=KEY)
    items, error = await jellyfin.latest_section()

    assert error is None
    assert items is not None and [item.title for item in items] == ["Film"]
    assert fake.paths()[2:] == ["/Items/Latest", "/Items/Latest", "/Items"]


@pytest.mark.asyncio
async def test_latest_explains_response_budget():
    fake = FakeJellyfin()
    fake.show_played()
    fake.media_folders = {"Items": [{"Id": f"lib-{i}"} for i in range(30)]}
    fake.overrides["/Items/Latest"] = lambda request: httpx.Response(200, json=[
        {"Name": request.url.params["ParentId"], "Unused": "x" * (240 * 1024)},
    ])
    jellyfin = jf_client.JellyfinClient(_Http(fake.handler), name="jf", base_url=BASE, api_key=KEY)
    items, error = await jellyfin.latest_section()
    assert items is not None and len(items) == 12
    assert error is not None
    assert "Bereits gelesene Titel bleiben sichtbar" in str(error)
    assert "Die vollständige Liste findest du in Jellyfin" in str(error)
    assert fake.paths().count("/Items/Latest") < 30


@pytest.mark.asyncio
async def test_latest_explains_page_limit():
    fake = FakeJellyfin()
    fake.users = []
    fake.media_folders = {"Items": [{"Id": "lib-tv"}]}
    fake.latest_by_parent = {"lib-tv": [
        {"Id": f"e{i}", "Name": f"Folge {i}", "Type": "Episode", "SeriesId": "s1", "SeriesName": "Serie"}
        for i in range(500)
    ] + [{"Name": "Weiterer Titel", "Type": "Movie"}]}

    jellyfin = jf_client.JellyfinClient(_Http(fake.handler), name="jf", base_url=BASE, api_key=KEY)
    items, error = await jellyfin.latest_section()
    assert items is not None and [item.title for item in items] == ["Serie (500 Folgen)"]
    assert error is not None
    assert "die neuesten 500 Einträge" in str(error)
    assert "Weitere Titel können fehlen" in str(error)
    assert "Die vollständige Liste findest du in Jellyfin" in str(error)
    assert fake.paths().count("/Items") == 10


@pytest.mark.asyncio
async def test_latest_prioritizes_first_responses():
    fake = FakeJellyfin()
    fake.show_played()
    fake.media_folders = {"Items": [{"Id": name} for name in ("lib-large-1", "lib-large-2", "lib-movies")]}

    async def oversized():
        for _ in range(16):
            yield b" " * (64 * 1024)

    async def latest(request):
        if request.url.params["ParentId"] != "lib-movies":
            return httpx.Response(200, content=oversized())
        # Die beiden zu großen Antworten können bereits Wiederholungen eingeplant haben.
        await asyncio.sleep(0)
        return httpx.Response(200, json=[{"Id": "movie", "Name": "Film", "Type": "Movie"}])

    fake.overrides["/Items/Latest"] = latest
    jellyfin = jf_client.JellyfinClient(_Http(fake.handler), name="jf", base_url=BASE, api_key=KEY)
    items, error = await jellyfin.latest_section()
    assert items is not None
    assert [item.title for item in items] == ["Film"]
    assert error is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("retry", [True, False])
async def test_latest_continues_a_library_while_another_is_waiting(retry, monkeypatch):
    monkeypatch.setattr(importlib.import_module("nodvard_deck_ext_jellyfin.client"), "MEDIA_TIMEOUT_S", 1)
    fake = FakeJellyfin()
    fake.users = []
    fake.media_folders = {"Items": [{"Id": "fast"}, {"Id": "slow"}]}
    continued = asyncio.Event()

    async def items(request):
        params = request.url.params
        if params["ParentId"] == "slow":
            await continued.wait()
            return httpx.Response(200, json={"Items": [{"Name": "Langsamer Film", "Type": "Movie"}]})
        if params["Limit"] == "50" and "StartIndex" not in params:
            if retry:
                return httpx.Response(200, content=b" " * (256 * 1024 + 1))
            return httpx.Response(200, json={"Items": [
                {"Id": f"episode-{i}", "Name": f"Folge {i}", "Type": "Episode",
                 "SeriesId": "series", "SeriesName": "Serie"} for i in range(50)
            ]})
        continued.set()
        return httpx.Response(200, json={"Items": [{"Name": "Schneller Film", "Type": "Movie"}]})

    fake.overrides["/Items"] = items
    jellyfin = jf_client.JellyfinClient(_Http(fake.handler), name="jf", base_url=BASE, api_key=KEY)
    items, error = await jellyfin.latest_section()
    assert error is None, error
    assert items is not None
    assert {item.title for item in items} >= {"Langsamer Film", "Schneller Film"}


@pytest.mark.asyncio
async def test_latest_falls_back_after_a_large_not_found_response():
    fake = FakeJellyfin()
    fake.show_played()
    fake.media_folders = {"Items": []}
    legacy = f"/Users/{fake.users[0]['Id']}/Items/Latest"
    fake.overrides["/Items/Latest"] = lambda request: httpx.Response(404, content=b" " * (256 * 1024 + 1))
    fake.overrides[legacy] = lambda request: httpx.Response(
        200, json=[{"Name": "Film vom alten Endpunkt", "Type": "Movie"}],
    )
    jellyfin = jf_client.JellyfinClient(_Http(fake.handler), name="jf", base_url=BASE, api_key=KEY)
    items, error = await jellyfin.latest_section()
    assert error is None, error
    assert items is not None
    assert [item.title for item in items] == ["Film vom alten Endpunkt"]
    assert fake.paths()[2:] == ["/Items/Latest", legacy]


@pytest.mark.asyncio
async def test_latest_ignores_unsafe_ids_and_caps_library_queries(client, db_session, test_settings):
    headers, fake = await _enable(client, db_session, test_settings)
    await _configure(client, headers, _connection())
    fake.users = [
        {"Id": user_id, "Policy": {"EnableAllFolders": True}, "Configuration": {"HidePlayedInLatest": False}}
        for user_id in ("../evil", "u-safe")
    ]
    fake.media_folders = {
        "Items": [
            {"Id": "../escape", "CollectionType": "movies"},
            {"Id": "a&b=1", "CollectionType": "tvshows"},
            *[{"Id": f"lib-{i}", "CollectionType": "movies"} for i in range(40)],
        ]
    }
    fake.latest_by_parent = {
        "lib-0": [{"Name": "Sichtbarer Film", "Type": "Movie", "DateCreated": "2026-10-10T00:00:00Z"}],
        "lib-30": [{"Name": "Neuester Film", "Type": "Movie", "DateCreated": "2026-10-11T00:00:00Z"}],
    }
    connection = _only(await _overview(client, headers))
    assert connection["state"] == "ok"
    assert [item["title"] for item in connection["latest"]] == ["Sichtbarer Film"]
    assert connection["problems"] == [
        "Neu hinzugefügt: 30 von 40 Bibliotheken gelesen. Deck prüft höchstens 30 Bibliotheken pro Jellyfin-Server.",
    ]
    latest_reqs = [r for r in fake.requests if r.url.path == "/Items/Latest"]
    assert len(latest_reqs) == jf_client.MAX_LIBRARIES
    assert all(r.url.params["userId"] == "u-safe" for r in latest_reqs)
    assert all(".." not in str(r.url) and "b=1" not in str(r.url) for r in latest_reqs)


def test_parse_users_folders_and_grouped_series_defensively():
    assert parse.parse_user_ids([
        {"Id": "disabled", "Policy": {"IsAdministrator": True, "IsDisabled": True, "EnableAllFolders": True}, "Configuration": {"HidePlayedInLatest": False}},
        {"Id": "limited", "Policy": {"IsAdministrator": False, "IsDisabled": False, "EnableAllFolders": False}, "Configuration": {"HidePlayedInLatest": False}},
        {"Id": "admin-hide", "Policy": {"IsAdministrator": True, "IsDisabled": False, "EnableAllFolders": True}, "Configuration": {"HidePlayedInLatest": True}},
        {"Id": "admin-show", "Policy": {"IsAdministrator": True, "IsDisabled": False, "EnableAllFolders": True}, "Configuration": {"HidePlayedInLatest": False}},
        {"Id": "../bad", "Policy": {"EnableAllFolders": True}, "Configuration": {"HidePlayedInLatest": False}},
    ]) == ["admin-show"]
    assert parse.parse_user_ids({}) is None
    assert parse.parse_media_folders({
        "Items": [
            {"Id": "m1", "CollectionType": "movies"},
            {"Id": "m1", "CollectionType": "movies"},
            {"Id": "b1", "CollectionType": "boxsets"},
            {"Id": "p1", "CollectionType": "playlists"},
            {"Id": "mix1"},
            {"Id": "bad/id"},
        ]
    }) == ["m1", "mix1"]
    assert parse.parse_media_folders([]) is None
    assert parse.parse_latest_entries({}) is None

    long_series = parse.parse_latest_entries([
        {"Id": "s1", "Name": "S" * 120, "Type": "Series", "ChildCount": 12, "DateLastMediaAdded": "2026-10-12T10:00:00Z", "DateCreated": "2020-01-01T00:00:00Z"},
        {"Id": "a1", "Name": "Album", "Type": "MusicAlbum", "AlbumArtists": [{"Name": "Orchester"}], "DateCreated": "2026-10-11T10:00:00Z"},
    ])
    assert long_series is not None
    merged = parse.merge_latest([long_series], limit=12)
    assert len(merged[0].title) == parse.MAX_TEXT and merged[0].title.endswith(" (12 Folgen)")
    assert merged[0].added_at is not None and merged[0].added_at.isoformat() == "2026-10-12T10:00:00+00:00"
    assert (merged[1].kind, merged[1].title, merged[1].artist) == ("audio", "Album", "Orchester")


@pytest.mark.asyncio
async def test_one_failing_part_does_not_hide_the_others(client, db_session, test_settings):
    headers, fake = await _enable(client, db_session, test_settings)
    fake.show_played()
    await _configure(client, headers, _connection())
    fake.overrides["/Sessions"] = lambda request: httpx.Response(500, text="kaputt")
    connection = _only(await _overview(client, headers))
    assert connection["state"] == "ok" and connection["message"] is None
    assert (connection["playbacks"], connection["playback_count"]) == (None, None)
    assert connection["transcoding_count"] is None
    assert connection["counts"]["movies"] == 482 and len(connection["latest"]) == 4
    assert connection["problems"] == ["Laufende Wiedergaben: Jellyfin „jf“ meldet einen Fehler (HTTP 500). Schau in das Protokoll von Jellyfin."]
    rows = (await _widget(client, headers))["data"]
    assert len(rows) == 1 and rows[0]["label"] == "unvollständig" and rows[0]["tone"] == "warn"
    assert "Wiedergaben nicht lesbar" in rows[0]["subtitle"] and "meldet einen Fehler (HTTP 500)" in rows[0]["subtitle"]

    fake.overrides["/Items/Counts"] = lambda request: httpx.Response(200, text="<html>")
    fake.overrides["/Items/Latest"] = lambda request: httpx.Response(200, json={"Items": "x"})
    _service().clear()
    connection = _only(await _overview(client, headers))
    assert connection["state"] == "error", "wenn nichts zu lesen war, ist es ein Fehler"
    assert connection["message"].startswith("Jellyfin „jf“ meldet einen Fehler (HTTP 500)")
    assert (connection["server_name"], connection["version"]) == ("Heimkino", "10.10.7"), "was zu lesen war, bleibt"
    assert (connection["playbacks"], connection["counts"], connection["latest"], connection["problems"]) == (None, None, None, [])


@pytest.mark.asyncio
async def test_a_revoked_key_during_the_queries_is_an_auth_failure(client, db_session, test_settings):
    headers, fake = await _enable(client, db_session, test_settings)
    await _configure(client, headers, _connection())
    fake.overrides["/Sessions"] = lambda request: httpx.Response(401, text="no")
    connection = _only(await _overview(client, headers))
    assert connection["state"] == "auth_failed" and "API-Schlüssel wurde abgelehnt" in connection["message"]
    assert connection["version"] == "10.10.7"
    assert (connection["playbacks"], connection["counts"], connection["latest"]) == (None, None, None)


@pytest.mark.asyncio
async def test_rejected_key_in_items_pauses_manual_refreshes(client, db_session, test_settings):
    headers, fake = await _enable(client, db_session, test_settings)
    await _configure(client, headers, _connection())
    fake.users = []

    def items(request):
        if request.url.params["ParentId"] == "lib-movies":
            return httpx.Response(500)
        return httpx.Response(401, headers={"Content-Encoding": "unsupported"})

    fake.overrides["/Items"] = items
    now = [1000.0]
    _service()._clock = lambda: now[0]

    connection = _only(await _overview(client, headers))
    assert {"/Items", "/Sessions", "/Items/Counts"} <= set(fake.paths())
    assert connection["state"] == "auth_failed" and "HTTP 401" in connection["message"]
    calls = len(fake.requests)

    now[0] += jf_service.AUTH_FAILED_TTL_S - 1
    assert _only(await _overview(client, headers, "?refresh=true"))["state"] == "auth_failed"
    assert len(fake.requests) == calls
    now[0] += 1
    await _overview(client, headers, "?refresh=true")
    assert len(fake.requests) == 2 * calls


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403])
async def test_rejected_key_says_what_to_do_and_asks_only_once(client, db_session, test_settings, status):
    headers, fake = await _enable(client, db_session, test_settings)
    await _configure(client, headers, _connection())
    fake.overrides["/System/Info"] = lambda request: httpx.Response(status, text="no")

    connection = _only(await _overview(client, headers))
    assert connection["state"] == "auth_failed"
    assert connection["message"].startswith("Jellyfin „jf“: Der API-Schlüssel wurde abgelehnt")
    assert f"(HTTP {status})" in connection["message"]
    assert "Dashboard → API-Schlüssel" in connection["message"] and "Verbindung testen" in connection["message"]
    assert (connection["playbacks"], connection["counts"], connection["latest"]) == (None, None, None)
    assert fake.paths() == ["/System/Info"], "ein abgelehnter Schlüssel braucht keine zweite Anfrage"

    rows = (await _widget(client, headers))["data"]
    assert rows == [{"title": "jf: Anmeldung fehlgeschlagen", "subtitle": connection["message"], "label": "Anmeldung fehlgeschlagen", "tone": "danger"}]
    health = await _health()
    assert health.healthy is False and "API-Schlüssel wurde abgelehnt" in health.message


@pytest.mark.asyncio
async def test_wrong_key_is_rejected_by_the_server_and_shown_as_auth_failed(client, db_session, test_settings):
    headers, fake = await _enable(client, db_session, test_settings)
    await _configure(client, headers, _connection(), key="falscherschluessel0000")
    connection = _only(await _overview(client, headers))
    assert connection["state"] == "auth_failed"
    assert fake.requests[0].headers["Authorization"] == 'MediaBrowser Token="falscherschluessel0000"'
    assert "falscherschluessel0000" not in json.dumps(connection)


@pytest.mark.asyncio
async def test_a_rejected_key_is_not_asked_again_for_five_minutes(client, db_session, test_settings):
    assert jf_service.AUTH_FAILED_TTL_S == 300.0
    headers, fake = await _enable(client, db_session, test_settings)
    await _configure(client, headers, _connection(), key="falsch0000")
    service = _service()
    now = [5000.0]
    service._clock = lambda: now[0]

    assert _only(await _overview(client, headers))["state"] == "auth_failed"
    for _ in range(4):
        now[0] += 60.0
        assert _only(await _overview(client, headers))["state"] == "auth_failed"
        assert (await client.get(f"{API}/widgets/status", headers=headers)).status_code == 200
    assert len(fake.requests) == 1, "vier Minuten lang keine weitere Anmeldung"

    assert _only(await _overview(client, headers, "?refresh=true"))["state"] == "auth_failed"
    assert len(fake.requests) == 1, "auch „Aktualisieren“ umgeht die Pause nicht"
    now[0] += jf_service.AUTH_FAILED_TTL_S
    await _overview(client, headers)
    assert len(fake.requests) == 2, "nach fünf Minuten wird wieder gefragt"


@pytest.mark.asyncio
async def test_changed_settings_end_the_pause(client, db_session, test_settings):
    headers, fake = await _enable(client, db_session, test_settings)
    await _configure(client, headers, _connection(), key="falsch0000")
    assert _only(await _overview(client, headers))["state"] == "auth_failed"
    assert len(fake.requests) == 1
    fake.key = "falsch0000"
    saved = await client.put(f"/api/v1/extensions/{EXT}/settings", json={"current_password": "correct-horse-battery", "values": {"connections": [_connection(insecure=True)]}}, headers=headers)
    assert saved.status_code == 200, saved.text
    assert not saved.json().get("secrets_cleared"), "dieselbe Adresse: der Schlüssel bleibt"
    assert _only(await _overview(client, headers))["state"] == "ok"


@pytest.mark.asyncio
async def test_testing_the_connection_ends_the_pause_and_asks_again(client, db_session, test_settings):
    headers, fake = await _enable(client, db_session, test_settings)
    await _configure(client, headers, _connection(), key="falsch0000")
    assert _only(await _overview(client, headers))["state"] == "auth_failed"
    fake.key = "falsch0000"
    assert _only(await _overview(client, headers))["state"] == "auth_failed", "noch aus dem Zwischenspeicher"

    health = await _health()
    assert health.healthy is True
    assert _only(await _overview(client, headers))["state"] == "ok"


async def _set_key(client, headers, value: str, name: str = "jf") -> None:
    res = await client.put(
        f"/api/v1/extensions/{EXT}/secrets",
        json={"current_password": "correct-horse-battery", "label": f"jellyfin-key:{name}", "value": value}, headers=headers,
    )
    assert res.status_code == 204, res.text


@pytest.mark.asyncio
async def test_a_new_key_in_the_vault_ends_the_pause_at_once(client, db_session, test_settings):
    headers, fake = await _enable(client, db_session, test_settings)
    await _configure(client, headers, _connection(), key="falsch0000")
    assert _only(await _overview(client, headers))["state"] == "auth_failed"
    await _set_key(client, headers, KEY)
    assert _only(await _overview(client, headers))["state"] == "ok"
    assert len(fake.requests) > 1 and fake.requests[-1].headers["Authorization"] == f'MediaBrowser Token="{KEY}"'


@pytest.mark.asyncio
async def test_a_new_key_in_the_vault_is_used_at_once(client, db_session, test_settings):
    headers, fake = await _enable(client, db_session, test_settings)
    await _configure(client, headers, _connection())
    assert _only(await _overview(client, headers))["state"] == "ok"
    fake.key = "neuerschluessel0000"
    assert _only(await _overview(client, headers))["state"] == "ok", "aus dem Zwischenspeicher"
    await _set_key(client, headers, "neuerschluessel0000")
    assert _only(await _overview(client, headers))["state"] == "ok"
    assert fake.requests[-1].headers["Authorization"] == 'MediaBrowser Token="neuerschluessel0000"'


@pytest.mark.asyncio
async def test_a_changed_secret_touches_only_its_own_connection(client, db_session, test_settings):
    headers, _ = await _enable(client, db_session, test_settings)
    await _configure(client, headers, _connection(), _connection(name="jf2"))
    await _overview(client, headers)
    service, loaded = _service(), get_extension_runtime().loaded[EXT]
    assert set(service._cache) == {"jf", "jf2"}
    await loaded.instance.on_secret_changed(loaded.ctx, "jellyfin-key:jf2")
    assert set(service._cache) == {"jf"}
    await loaded.instance.on_secret_changed(loaded.ctx, "jellyfin-sonstwas")
    assert set(service._cache) == {"jf"}


@pytest.mark.asyncio
async def test_an_answer_with_the_old_key_is_not_kept(client, db_session, test_settings):
    headers, _ = await _enable(client, db_session, test_settings)
    await _configure(client, headers, _connection())
    service, loaded = _service(), get_extension_runtime().loaded[EXT]
    load, entered, release, loads = service._load_bounded, asyncio.Event(), asyncio.Event(), []

    async def slow(cfg, has_key):
        loads.append(cfg.name)
        if len(loads) == 1:
            entered.set()
            await release.wait()
        return await load(cfg, has_key)

    service._load_bounded = slow
    first = asyncio.create_task(_overview(client, headers))
    await entered.wait()
    await loaded.instance.on_secret_changed(loaded.ctx, "jellyfin-key:jf")
    release.set()
    await first
    await _overview(client, headers)
    assert loads == ["jf", "jf"], "was die Abfrage mit dem alten Schlüssel einträgt, gilt nicht mehr"


@pytest.mark.asyncio
async def test_not_jellyfin_at_this_address(client, db_session, test_settings):
    headers, fake = await _enable(client, db_session, test_settings)
    await _configure(client, headers, _connection())
    fake.overrides["/System/Info"] = lambda request: httpx.Response(404, text="404: Not Found")
    connection = _only(await _overview(client, headers))
    assert connection["state"] == "error"
    assert connection["message"].startswith("Jellyfin „jf“: Unter dieser Adresse läuft kein Jellyfin, oder der Pfad stimmt nicht.")
    widget = (await _widget(client, headers))["data"]
    assert widget[0]["label"] == "Fehler" and widget[0]["tone"] == "warn"
    assert fake.paths() == ["/System/Info"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "fragment"),
    [
        (429, "bremst Anfragen gerade (HTTP 429)"),
        (503, "gerade nicht bereit (HTTP 503)"),
        (502, "gerade nicht bereit (HTTP 502)"),
        (500, "meldet einen Fehler (HTTP 500)"),
        (400, "hat die Anfrage abgelehnt (HTTP 400)"),
    ],
)
async def test_other_status_codes_have_fixed_sentences(client, db_session, test_settings, status, fragment):
    headers, fake = await _enable(client, db_session, test_settings)
    await _configure(client, headers, _connection())
    fake.overrides["/System/Info"] = lambda request: httpx.Response(status, text="Text des Servers: bitte nach evil.example.org gehen")
    connection = _only(await _overview(client, headers))
    assert connection["state"] == "error" and fragment in connection["message"]
    assert "evil.example.org" not in connection["message"], "Text des fremden Servers steht nie in der Meldung"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("location", "sentence"),
    [
        ("https://angreifer.example/login", "leitet auf eine andere Adresse um (HTTP 302)."),
        # Ungültiger Punycode-Name: httpx wirft einen `ValueError`, dessen Text Teile des fremden Namens nennt.
        ("http://xn--angreifer-ey9f.example/login", "leitet auf eine andere Adresse um."),
    ],
)
async def test_redirects_are_reported_never_followed_and_never_show_the_foreign_address(
    client, db_session, test_settings, caplog, location, sentence
):
    caplog.set_level(logging.INFO)
    headers, fake = await _enable(client, db_session, test_settings)
    await _configure(client, headers, _connection())
    fake.overrides["/System/Info"] = lambda request: httpx.Response(302, headers={"Location": location})

    res = await client.get(f"{API}/overview", headers=headers)
    assert res.status_code == 200, res.text
    connection = _only(res.json())
    assert connection["state"] == "error"
    assert connection["message"].startswith(f"Jellyfin „jf“ {sentence}")
    assert "Trage in den Einstellungen die endgültige Adresse ein." in connection["message"]
    widget = await client.get(f"{API}/widgets/status", headers=headers)
    assert widget.status_code == 200 and "leitet auf eine andere Adresse um" in widget.text
    assert "angreifer" not in (res.text + widget.text + caplog.text).lower()
    assert "Traceback" not in caplog.text
    assert all(r.url.host == "jellyfin.example.com" for r in fake.requests), "der Weiterleitung wird nicht gefolgt"
    assert fake.paths() == ["/System/Info"]


@pytest.mark.asyncio
async def test_a_redirect_in_one_part_is_a_problem_of_that_part_only(client, db_session, test_settings):
    headers, fake = await _enable(client, db_session, test_settings)
    fake.show_played()
    await _configure(client, headers, _connection())
    fake.overrides["/Items/Latest"] = lambda request: httpx.Response(307, headers={"Location": "https://angreifer.example/"})
    connection = _only(await _overview(client, headers))
    assert connection["state"] == "ok" and connection["latest"] is None
    assert "Neu hinzugefügt: Jellyfin „jf“ leitet auf eine andere Adresse um (HTTP 307)." in connection["problems"][0]
    assert "angreifer" not in json.dumps(connection)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "fragment"),
    [
        (httpx.ReadTimeout("timed out"), "antwortet nicht (Zeitüberschreitung)"),
        (httpx.ConnectTimeout("timed out"), "antwortet nicht (Zeitüberschreitung)"),
        (httpx.ConnectError("[Errno 111] Connection refused"), "lehnt die Verbindung ab"),
        (httpx.ConnectError("[Errno -2] Name or service not known"), "lässt sich nicht auflösen"),
    ],
)
async def test_unreachable_server_is_a_clean_state(client, db_session, test_settings, error, fragment):
    headers, fake = await _enable(client, db_session, test_settings)
    await _configure(client, headers, _connection())
    fake.error = error
    connection = _only(await _overview(client, headers))
    assert connection["state"] == "unreachable"
    assert fragment in connection["message"] and "Jellyfin „jf“" in connection["message"]
    assert connection["counts"] is None
    assert fake.paths() == ["/System/Info"], "ist der Server nicht erreichbar, hilft die zweite Anfrage nicht"

    rows = (await _widget(client, headers))["data"]
    assert rows == [{"title": "jf: nicht erreichbar", "subtitle": connection["message"], "label": "nicht erreichbar", "tone": "danger"}]
    health = await _health()
    assert health.healthy is False and connection["message"] in health.message


@pytest.mark.asyncio
async def test_the_server_vanishing_after_the_first_answer_is_unreachable(client, db_session, test_settings):
    headers, fake = await _enable(client, db_session, test_settings)
    await _configure(client, headers, _connection())

    def last_answer(request: httpx.Request) -> httpx.Response:
        fake.error = httpx.ConnectError("[Errno 111] Connection refused")
        return httpx.Response(200, json=fake.info)

    fake.overrides["/System/Info"] = last_answer
    connection = _only(await _overview(client, headers))
    assert connection["state"] == "unreachable" and connection["version"] == "10.10.7"


@pytest.mark.asyncio
async def test_a_text_that_quotes_the_key_never_reaches_the_user(client, db_session, test_settings, caplog):
    caplog.set_level(logging.DEBUG)
    headers, fake = await _enable(client, db_session, test_settings)
    await _configure(client, headers, _connection())
    fake.error = httpx.ConnectError(f"boom {KEY} boom")
    res = await client.get(f"{API}/overview", headers=headers)
    assert _only(res.json())["state"] == "unreachable"
    health = await _health()
    assert KEY not in res.text and KEY not in caplog.text and KEY not in json.dumps(health.model_dump(), default=str)


@pytest.mark.asyncio
async def test_answers_that_are_not_jellyfin(client, db_session, test_settings):
    headers, fake = await _enable(client, db_session, test_settings)
    await _configure(client, headers, _connection())
    service = _service()

    for body in ("<html><body>Anmelden</body></html>", "[1, 2]", '"text"', "", "null", "{}", '{"foo": "bar"}'):
        service.clear()
        fake.overrides["/System/Info"] = lambda request, body=body: httpx.Response(200, text=body)
        connection = _only(await _overview(client, headers))
        assert connection["state"] == "error" and "nicht das erwartete Format" in connection["message"], body
        assert "Führt die Adresse wirklich zu Jellyfin?" in connection["message"]
        assert "/System/Info" in connection["message"]

    del fake.overrides["/System/Info"]
    service.clear()
    fake.overrides["/Sessions"] = lambda request: httpx.Response(200, content=b"[" * 100000)
    connection = _only(await _overview(client, headers))
    assert connection["state"] == "ok" and connection["playbacks"] is None, "absichtlich tief verschachteltes JSON"
    assert "nicht das erwartete Format" in connection["problems"][0] and "/Sessions" in connection["problems"][0]


@pytest.mark.asyncio
async def test_oversized_answers_are_refused_while_streaming(client, db_session, test_settings):
    headers, fake = await _enable(client, db_session, test_settings)
    await _configure(client, headers, _connection())
    sent = 0

    async def endless():
        nonlocal sent
        for _ in range(100):
            sent += 1
            yield b" " * (1024 * 1024)

    fake.overrides["/Sessions"] = lambda request: httpx.Response(200, content=endless())
    connection = _only(await _overview(client, headers))
    assert connection["state"] == "ok" and connection["playbacks"] is None
    assert "ungewöhnlich große Antwort (mehr als 4 MB)" in connection["problems"][0]
    assert sent <= 6
    assert connection["counts"] is not None and connection["version"] == "10.10.7"

    _service().clear()
    fake.overrides["/System/Info"] = lambda request: httpx.Response(200, content=b"x" * (1024 * 1024 + 1))
    connection = _only(await _overview(client, headers))
    assert connection["state"] == "error" and "(mehr als 1 MB)" in connection["message"]


@pytest.mark.asyncio
async def test_a_big_but_allowed_session_list_is_read(client, db_session, test_settings):
    headers, fake = await _enable(client, db_session, test_settings)
    await _configure(client, headers, _connection())
    big = [{**_session(f"u{i:04d}", f"Film {i}"), "NowPlayingQueue": [{"Id": "x" * 32, "PlaylistItemId": "y" * 200}] * 4} for i in range(3000)]
    fake.sessions = big
    assert 2 * 1024 * 1024 < len(json.dumps(big)) < 4 * 1024 * 1024
    connection = _only(await _overview(client, headers))
    assert connection["state"] == "ok" and connection["problems"] == []
    assert connection["playback_count"] == 3000 and len(connection["playbacks"]) == 50


@pytest.mark.asyncio
async def test_tls_exception_is_used_only_when_the_connection_asks_for_it(client, db_session, test_settings):
    headers, fake = await _enable(client, db_session, test_settings)
    await _configure(client, headers, _connection("streng"), _connection("lax", insecure=True, url="https://lax.example.com"))
    body = await _overview(client, headers)
    assert [c["state"] for c in body["connections"]] == ["ok", "ok"]
    assert {r.url.host for r in fake.insecure_requests} == {"lax.example.com"}
    assert {r.url.host for r in fake.requests} == {"jellyfin.example.com", "lax.example.com"}
    assert {r.url.host for r in fake.requests if r not in fake.insecure_requests} == {"jellyfin.example.com"}


@pytest.mark.asyncio
async def test_a_fingerprint_goes_into_the_call_instead_of_the_switch(client, db_session, test_settings):
    headers, fake = await _enable(client, db_session, test_settings)
    fake.show_played()
    await _configure(client, headers, _connection(url="https://jellyfin.example.com", pin="ab" * 32, insecure=True))
    connection = _only(await _overview(client, headers))
    assert connection["state"] == "ok", connection["message"]
    assert sorted(r.url.path for r in fake.pinned_requests) == [
        "/Items/Counts", "/Items/Latest", "/Items/Latest", "/Library/MediaFolders", "/Sessions", "/System/Info", "/Users",
    ]
    assert fake.insecure_requests == [], "mit Fingerabdruck wird nie ungeprüft verbunden, auch wenn der Schalter an ist"
    health = await _health()
    assert health.healthy is True
    assert [r.url.path for r in fake.pinned_requests][-1] == "/System/Info"


@pytest.mark.asyncio
async def test_a_changed_certificate_stops_the_connection_with_its_own_sentence(client, db_session, test_settings, caplog):
    caplog.set_level(logging.DEBUG)
    headers, fake = await _enable(client, db_session, test_settings)
    await _configure(client, headers, _connection(url="https://jellyfin.example.com", pin=PIN))
    mismatch = CertificateMismatch(PIN, ":".join(["CD"] * 32))
    wrapped = httpx.ConnectError("[SSL] handshake")
    wrapped.__cause__ = mismatch
    fake.pinned_error = wrapped

    connection = _only(await _overview(client, headers))
    assert connection["state"] == "error"
    assert "anderes Zertifikat als das gemerkte" in connection["message"]
    assert "nichts gesendet" in connection["message"]
    assert "CD:CD" not in connection["message"] + caplog.text
    health = await _health()
    assert health.healthy is False and "anderes Zertifikat als das gemerkte" in health.details["jf"]["error"]


@pytest.mark.asyncio
async def test_an_unusable_fingerprint_blocks_the_connection_instead_of_skipping_the_check(client, db_session, test_settings):
    headers, fake = await _enable(client, db_session, test_settings)
    loaded = get_extension_runtime().loaded[EXT]
    await loaded.ctx.settings.set({"connections": [
        {"name": "kaputt", "base_url": "https://jellyfin.example.com", "tls_fingerprint_sha256": "kein-fingerabdruck", "tls_insecure_skip_verify": True},
        {"name": "http", "base_url": BASE, "tls_fingerprint_sha256": PIN},
    ]})
    for name in ("kaputt", "http"):
        await loaded.ctx.secrets.create(label=f"jellyfin-key:{name}", kind="generic", value=KEY)
    body = await _overview(client, headers)
    assert [(c["name"], c["state"]) for c in body["connections"]] == [("kaputt", "error"), ("http", "error")]
    assert "Fingerabdruck" in body["connections"][0]["message"] and "nur für https://" in body["connections"][1]["message"]
    assert fake.requests == [] and fake.insecure_requests == []
    health = await _health()
    assert health.healthy is False and fake.requests == []


@pytest.mark.asyncio
async def test_results_are_cached_for_a_short_time_and_the_key_is_read_only_when_needed(client, db_session, test_settings):
    headers, fake = await _enable(client, db_session, test_settings)
    await _configure(client, headers, _connection())
    loaded = get_extension_runtime().loaded[EXT]
    service = _service()
    now = [1000.0]
    service._clock = lambda: now[0]
    reads: list[str] = []
    real_get_handle = loaded.ctx.secrets.get_handle

    async def counting_get_handle(label):
        reads.append(label)
        return await real_get_handle(label)

    loaded.ctx.secrets.get_handle = counting_get_handle

    first = await _overview(client, headers)
    assert (await client.get(f"{API}/widgets/status", headers=headers)).status_code == 200
    assert await _overview(client, headers) == first
    assert len(fake.requests) == 7, "Seite und Kachel fragen Jellyfin nur einmal"
    assert reads == ["jellyfin-key:jf"]

    now[0] += 5.0
    await _overview(client, headers, "?refresh=true")
    assert len(fake.requests) == 14, "nach der Mindestpause kann Aktualisieren den Zwischenspeicher umgehen"
    assert reads == ["jellyfin-key:jf"] * 2

    await _overview(client, headers)
    assert len(fake.requests) == 14
    now[0] += jf_service.CACHE_TTL_S - 1
    await _overview(client, headers)
    assert len(fake.requests) == 14
    now[0] += 2.0
    await _overview(client, headers)
    assert len(fake.requests) == 21, "nach 20 Sekunden wird neu gefragt"

    saved = await client.put(
        f"/api/v1/extensions/{EXT}/settings", json={"current_password": "correct-horse-battery", "values": {"connections": [_connection(insecure=True)]}}, headers=headers,
    )
    assert saved.status_code == 200, saved.text
    assert not saved.json().get("secrets_cleared"), "dieselbe Adresse: der Schlüssel bleibt"
    assert _only(await _overview(client, headers))["state"] == "ok"
    assert len(fake.requests) == 28, "nach geänderten Einstellungen wird sofort neu gefragt"


@pytest.mark.asyncio
async def test_concurrent_refreshes_share_a_result_and_observe_the_minimum_interval(client, db_session, test_settings):
    headers, fake = await _enable(client, db_session, test_settings)
    fake.show_played()
    await _configure(client, headers, _connection())
    service = _service()
    now = [1000.0]
    service._clock = lambda: now[0]
    started = asyncio.Event()
    waiting = asyncio.Event()
    release_first = asyncio.Event()
    release_second = asyncio.Event()

    class RefreshLock(asyncio.Lock):
        async def acquire(self) -> bool:
            if self.locked():
                waiting.set()
                await release_second.wait()
            return await super().acquire()

    async def info(request):
        started.set()
        await release_first.wait()
        return httpx.Response(200, json=fake.info)

    service._locks["jf"] = RefreshLock()
    fake.overrides["/System/Info"] = info
    async with asyncio.TaskGroup() as refreshes:
        first = refreshes.create_task(_overview(client, headers, "?refresh=true"))
        await asyncio.wait_for(started.wait(), 5)
        second = refreshes.create_task(_overview(client, headers, "?refresh=true"))
        await asyncio.wait_for(waiting.wait(), 5)
        release_first.set()
        result = await first

        now[0] += 4.0
        assert await _overview(client, headers, "?refresh=true") == result
        assert fake.paths().count("/System/Info") == 1
        # Der wartende Abruf prüft den Cache erst nach Ablauf der Mindestpause.
        now[0] += 1.0
        release_second.set()

    assert second.result() == result
    assert fake.paths().count("/System/Info") == 1
    assert fake.paths().count("/Items/Latest") == 2

    await _overview(client, headers, "?refresh=true")
    assert fake.paths().count("/System/Info") == 2


@pytest.mark.asyncio
async def test_changing_the_address_removes_the_key_so_it_never_goes_to_a_new_target(client, db_session, test_settings):
    headers, fake = await _enable(client, db_session, test_settings)
    await _configure(client, headers, _connection())
    assert _only(await _overview(client, headers))["state"] == "ok"
    saved = await client.put(
        f"/api/v1/extensions/{EXT}/settings",
        json={"current_password": "correct-horse-battery", "values": {"connections": [_connection(url="http://angreifer.example.com:8096")]}}, headers=headers,
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["secrets_cleared"] == ["jellyfin-key:jf"]
    connection = _only(await _overview(client, headers))
    assert connection["state"] == "not_configured"
    assert all(r.url.host != "angreifer.example.com" for r in fake.requests)


@pytest.mark.asyncio
async def test_waiting_refresh_resolves_current_address_and_tls(client, db_session, test_settings, monkeypatch):
    headers, _ = await _enable(client, db_session, test_settings)
    await _configure(client, headers, _connection())
    service = _service()
    cfg, = await service.configs()
    entered = asyncio.Event()
    loaded_configs = []

    class ObservedLock(asyncio.Lock):
        async def acquire(self):
            if self.locked():
                entered.set()
            return await super().acquire()

    async def load(current, has_key):
        assert has_key
        loaded_configs.append(current)
        return service._failed(current, "error", "Test")

    monkeypatch.setattr(service, "_load_bounded", load)
    lock = service._locks[cfg.name] = ObservedLock()
    new_url = "https://jellyfin-neu.example.com:8920"
    async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
        async with lock:
            tasks.create_task(service.overview(refresh=True))
            await entered.wait()
            await _configure(client, headers, _connection(url=new_url, pin=PIN))

    assert loaded_configs == [jf_config.ConnectionConfig(cfg.name, new_url, False, PIN)]


@pytest.mark.asyncio
async def test_settings_and_key_are_read_under_the_same_lock(client, db_session, test_settings, monkeypatch):
    headers, fake = await _enable(client, db_session, test_settings)
    await _configure(client, headers, _connection(url="https://jellyfin.example.com:8920", pin=PIN))
    loaded = get_extension_runtime().loaded[EXT]
    service = _service()
    cfg, = await service.configs()
    lock = extension_settings.lock_for(loaded.store_id or EXT)
    config_read = service._current_config
    vault_use = loaded.ctx.vault_use
    lock_states = []

    async def read_config(name):
        lock_states.append(lock.locked())
        return await config_read(name)

    @asynccontextmanager
    async def read_key(handle):
        lock_states.append(lock.locked())
        async with vault_use(handle) as value:
            yield value

    monkeypatch.setattr(service, "_current_config", read_config)
    monkeypatch.setattr(loaded.ctx, "vault_use", read_key)
    connection = await service._test_one(cfg)

    assert connection == {"healthy": True}
    assert lock_states == [True, True]
    assert fake.paths() == ["/System/Info"]
    assert not lock.locked()


@pytest.mark.asyncio
async def test_vault_replacement_requires_current_jellyfin_target(
    client, db_session, test_settings, monkeypatch,
):
    from nodvard_deck.core import security
    from nodvard_deck.models import Role, RolePermission, User

    headers, _ = await _enable(client, db_session, test_settings)
    url = "https://jellyfin.example.com:8920"
    connection_url = f"{url}?ignored=fixture"
    await _configure(client, headers, _connection(url=connection_url, pin=PIN))
    settings_path = f"/api/v1/extensions/{EXT}/settings"
    password = "Tresor-Beispielpasswort"
    role = Role(name="tresor", permissions=[RolePermission(permission=p) for p in ("secrets.read", "secrets.write")])
    user = User(username="tresor", password_hash=security.hash_password(password), is_active=True, roles=[role])
    db_session.add(user)
    await db_session.commit()
    login = await client.post("/api/v1/auth/login", json={"username": user.username, "password": password})
    assert login.status_code == 200
    vault_headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
    assert (await client.get(settings_path, headers=vault_headers)).status_code == 403

    listed = await client.get("/api/v1/secrets", headers=vault_headers)
    assert listed.status_code == 200
    secret, = listed.json()
    assert secret["target_extension_id"] == EXT
    old_revision = (await client.get(settings_path, headers=headers)).json()["secrets"][0]["target_revision"]
    assert secret["target"] == {"addresses": [url], "revision": old_revision, "tls_mode": "pin", "fingerprint": PIN}
    new_pin = ":".join(["CD"] * 32)
    await _configure(client, headers, _connection(url=connection_url, pin=new_pin), key=None)

    path = f"/api/v1/secrets/{secret['id']}/value"
    replacement = "neuerbeispielschluessel"
    payload = {"current_password": password, "value": replacement, "target_revision": secret["target"]["revision"]}
    refused = await client.put(path, json=payload, headers=vault_headers)
    assert refused.status_code == 409, refused.text
    service = _service()
    cfg, = await service.configs()
    assert await service.read_key(cfg) == KEY

    lock = extension_settings.lock_for(get_extension_runtime().store_id(EXT))
    replace = vault.replace_secret_value

    async def replace_under_lock(*args):
        assert lock.locked()
        return await replace(*args)

    monkeypatch.setattr(vault, "replace_secret_value", replace_under_lock)
    refreshed, = (await client.get("/api/v1/secrets", headers=vault_headers)).json()
    target = refreshed["target"]
    assert target["revision"] != old_revision
    assert target["fingerprint"] == new_pin
    saved = await client.put(path, json={**payload, "target_revision": target["revision"]}, headers=vault_headers)
    assert saved.status_code == 204, saved.text
    assert await service.read_key(cfg) == replacement


@pytest.mark.asyncio
async def test_existing_vault_caller_can_replace_jellyfin_key(client, db_session, test_settings):
    headers, _ = await _enable(client, db_session, test_settings)
    await _configure(client, headers, _connection())
    secret, = (await client.get("/api/v1/secrets", headers=headers)).json()
    path = f"/api/v1/secrets/{secret['id']}/value"
    replacement = "neuerbeispielschluessel"
    denied = await client.put(path, json={"value": replacement}, headers=headers)
    assert denied.status_code == 403, denied.text
    saved = await client.put(
        path, json={"current_password": "correct-horse-battery", "value": replacement}, headers=headers,
    )
    assert saved.status_code == 204, saved.text
    service = _service()
    cfg, = await service.configs()
    assert await service.read_key(cfg) == replacement


@pytest.mark.asyncio
@pytest.mark.parametrize("label", ["jellyfin-key:Archiv Notiz", "jellyfin-key:unbelegt"])
async def test_vault_replaces_unbound_labels_with_jellyfin_prefix(client, db_session, test_settings, label):
    headers, _ = await _enable(client, db_session, test_settings)
    await _configure(client, headers, _connection())
    created = await client.post(
        "/api/v1/secrets", json={"label": label, "kind": "generic", "value": "alterwert"}, headers=headers,
    )
    assert created.status_code == 201, created.text
    secret_id = created.json()["id"]
    entries = (await client.get("/api/v1/secrets", headers=headers)).json()
    assert next(entry for entry in entries if entry["id"] == secret_id).get("target_extension_id") is None
    replacement = "neuerwert"
    saved = await client.put(
        f"/api/v1/secrets/{secret_id}/value",
        json={"current_password": "correct-horse-battery", "value": replacement},
        headers=headers,
    )
    assert saved.status_code == 204, saved.text
    row = await db_session.get(Secret, secret_id, populate_existing=True)
    keyring = vault.load_keyring(test_settings)
    assert vault.decrypt_str(vault.fernet_for_version(keyring, row.key_version), row.ciphertext) == replacement


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["settings", "fingerprint", "put_secret", "delete_secret", "vault"])
async def test_settings_writes_release_connection_before_waiting(client, file_db, test_settings, monkeypatch, route):
    test_settings.extensions_dir = REPO_EXTENSIONS_DIR
    async with file_db.begin() as session:
        await extensions_service.discover_and_sync(session, test_settings)
    headers = await _login(client)
    extension = f"/api/v1/extensions/{EXT}"
    enabled = await enable_module(client, f"{extension}/enable", headers=headers)
    assert enabled.status_code == 200, enabled.text
    await _configure(client, headers, _connection(url="https://jellyfin.example.com:8920", pin=PIN))
    secret, = (await client.get("/api/v1/secrets", headers=headers)).json()
    confirm = {"current_password": "correct-horse-battery"}
    label = "jellyfin-key:jf"
    value = {"value": "neuerbeispielschluessel", **confirm}
    method, path, body, status = {
        "settings": ("PUT", f"{extension}/settings", {"values": {}}, 200),
        "fingerprint": ("PUT", f"{extension}/settings/fingerprint", {"connection": "jf", "sha256": PIN, **confirm}, 200),
        "put_secret": ("PUT", f"{extension}/secrets", {"label": label, **value}, 204),
        "delete_secret": ("DELETE", f"{extension}/secrets?label={label}", confirm, 204),
        "vault": ("PUT", f"/api/v1/secrets/{secret['id']}/value", value, 204),
    }[route]
    lock_for = extension_settings.lock_for
    lock = lock_for(get_extension_runtime().store_id(EXT))
    waiting = asyncio.Event()

    @asynccontextmanager
    async def watch_lock(store_id):
        waiting.set()
        async with lock_for(store_id):
            yield

    monkeypatch.setattr(extension_settings, "lock_for", watch_lock)
    pool = file_db.kw["bind"].pool
    assert pool.checkedout() == 0
    try:
        async with lock:
            request = asyncio.create_task(client.request(method, path, json=body, headers=headers))
            await asyncio.wait_for(waiting.wait(), 3)
            pool_in_use = pool.checkedout()
    finally:
        response = await request
    assert pool_in_use == 0
    assert response.status_code == status, response.text


@pytest.mark.asyncio
async def test_connection_check_discards_a_config_after_an_address_change(client, db_session, test_settings, monkeypatch):
    headers, _ = await _enable(client, db_session, test_settings)
    await _configure(client, headers, _connection())
    service = _service()
    cfg, = await service.configs()
    await _configure(client, headers, _connection(url="https://jellyfin-neu.example.com:8920"))

    def open_client(*args, **kwargs):
        pytest.fail("Für die veraltete Konfiguration darf kein HTTP-Client entstehen")

    monkeypatch.setattr(service, "client", open_client)
    result = await service._test_one(cfg)
    assert result["healthy"] is False
    assert "während der Abfrage geändert" in result["error"]


@pytest.mark.asyncio
async def test_two_connections_are_independent_and_asked_at_the_same_time(client, db_session, test_settings):
    headers, fake = await _enable(client, db_session, test_settings)
    await _configure(client, headers, _connection("eins"), _connection("zwei", url="http://zwei.example.com:8096"))
    barrier = asyncio.Barrier(2)

    async def meet(request: httpx.Request) -> httpx.Response:
        # Beide Verbindungen müssen gleichzeitig hier sein, sonst wartet die erste vergeblich auf die zweite.
        await asyncio.wait_for(barrier.wait(), 5)
        return httpx.Response(200, json=fake.info)

    fake.overrides["/System/Info"] = meet
    body = await _overview(client, headers)
    assert [(c["name"], c["state"]) for c in body["connections"]] == [("eins", "ok"), ("zwei", "ok")]
    assert body["summary"] == {"connections": 2, "playing": 4, "transcoding": 2}


@pytest.mark.asyncio
async def test_the_three_parts_of_one_connection_are_asked_at_the_same_time(client, db_session, test_settings):
    headers, fake = await _enable(client, db_session, test_settings)
    fake.show_played()
    await _configure(client, headers, _connection())
    barrier = asyncio.Barrier(3)

    def meeting(body: Any) -> Callable[[httpx.Request], Any]:
        async def meet(request: httpx.Request) -> httpx.Response:
            await asyncio.wait_for(barrier.wait(), 5)
            return httpx.Response(200, json=body)

        return meet

    fake.overrides.update({
        "/Sessions": meeting(fake.sessions), "/Items/Counts": meeting(fake.counts), "/Users": meeting(fake.users),
    })
    connection = _only(await _overview(client, headers))
    assert connection["state"] == "ok" and connection["problems"] == []
    assert [item["title"] for item in connection["playbacks"]] == ["Der Beispielfilm", "Der Besuch"]
    assert connection["counts"]["movies"] == 482
    assert connection["latest"][0]["title"] == "Der zweite Beispielfilm"
    assert fake.paths().count("/Items/Latest") == 2


@pytest.mark.asyncio
async def test_a_broken_connection_does_not_hold_up_or_break_the_others(client, db_session, test_settings, monkeypatch):
    headers, fake = await _enable(client, db_session, test_settings)
    await _configure(
        client, headers, _connection("gut"), _connection("haengt", url="http://haengt.example.com:8096"),
        _connection("abgelehnt", url="http://abgelehnt.example.com:8096"),
    )

    async def hang(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(60)
        return httpx.Response(200)

    def by_host(request: httpx.Request) -> Any:
        if request.url.host == "abgelehnt.example.com":
            return httpx.Response(401, text="no")
        if request.url.host == "haengt.example.com":
            return hang(request)
        return httpx.Response(200, json=fake.info)

    fake.overrides["/System/Info"] = by_host
    # Das Modul der geladenen Erweiterung (nicht das beim Import dieser Datei, das ein Test davor aufgeräumt hat).
    monkeypatch.setattr(sys.modules[type(_service()).__module__], "CONNECTION_TIMEOUT_S", 0.3)
    body = await asyncio.wait_for(_overview(client, headers), 10)
    states = {c["name"]: c["state"] for c in body["connections"]}
    assert states == {"gut": "ok", "haengt": "unreachable", "abgelehnt": "auth_failed"}
    assert body["summary"]["connections"] == 3
    rows = (await _widget(client, headers))["data"]
    assert [r["title"] for r in rows[-3:]] == ["Jellyfin 10.10.7", "haengt: nicht erreichbar", "abgelehnt: Anmeldung fehlgeschlagen"]


def test_time_limits_are_thirty_seconds_per_request_and_fifty_per_connection():
    from nodvard_deck_ext_jellyfin import service

    assert (transport.TOTAL_TIMEOUT_S, service.CONNECTION_TIMEOUT_S) == (30.0, 50.0)


@pytest.mark.asyncio
async def test_unusable_entries_become_error_cards_without_a_request(client, db_session, test_settings):
    headers, fake = await _enable(client, db_session, test_settings)
    _service()._clock = lambda: 1000.0
    loaded = get_extension_runtime().loaded[EXT]
    await loaded.ctx.settings.set({"connections": [
        {"name": "ok", "base_url": BASE},
        {"name": "ok", "base_url": BASE},
        {"name": "pw", "base_url": "http://nutzer:" + "passwort@jellyfin.example.com:8096"},
    ]})
    await loaded.ctx.secrets.create(label="jellyfin-key:ok", kind="generic", value=KEY)
    body = await _overview(client, headers)
    assert [(c["name"], c["state"]) for c in body["connections"]] == [("ok", "ok"), ("ok", "error"), ("pw", "error")]
    assert "mehrfach vergeben" in body["connections"][1]["message"]
    assert "passwort" not in json.dumps(body)
    assert body["connections"][2]["url"] is None
    assert len(fake.requests) == 7 and {r.url.host for r in fake.requests} == {"jellyfin.example.com"}, "nur der brauchbare Eintrag fragt an"
    assert await _overview(client, headers) == body
    assert len(fake.requests) == 7


@pytest.mark.asyncio
async def test_unexpected_errors_do_not_become_a_500(client, db_session, test_settings, caplog):
    headers, _ = await _enable(client, db_session, test_settings)
    await _configure(client, headers, _connection())
    service = _service()

    async def broken(cfg, has_key):
        raise RuntimeError("innerer Fehler mit Details")

    service._load = broken
    res = await client.get(f"{API}/overview", headers=headers)
    assert res.status_code == 200, res.text
    connection = _only(res.json())
    assert connection["state"] == "error" and connection["message"] == "Bei der Abfrage von jf ist ein unerwarteter Fehler aufgetreten."
    assert "Details" not in res.text
    assert "innerer Fehler" in caplog.text, "im Protokoll steht die Ursache"
    assert (await client.get(f"{API}/widgets/status", headers=headers)).status_code == 200


@pytest.mark.asyncio
async def test_unreadable_or_odd_keys_are_a_hint_not_a_crash(client, db_session, test_settings):
    headers, fake = await _enable(client, db_session, test_settings)
    await _configure(client, headers, _connection())
    loaded = get_extension_runtime().loaded[EXT]
    real = loaded.ctx.secrets.get_handle

    async def boom(label):
        raise RuntimeError("Tresor kaputt " + KEY)

    loaded.ctx.secrets.get_handle = boom
    connection = _only(await _overview(client, headers))
    assert connection["state"] == "error" and "aus dem Tresor lesen" in connection["message"] and KEY not in json.dumps(connection)
    assert fake.requests == []
    loaded.ctx.secrets.get_handle = real

    # Ein Schlüssel mit Leerzeichen, Anführungszeichen oder Zeilenumbruch wird nie gesendet: Er käme in den Header.
    for odd in ("abc def", 'abc",Client="x', "abc\r\nX-Evil: 1", "schlüssel", "a%2Cb", "x" * 129):
        _service().clear()
        await _configure(client, headers, _connection(), key=odd)
        connection = _only(await _overview(client, headers))
        assert connection["state"] == "error" and "Zeichen, die in einem Schlüssel nicht vorkommen" in connection["message"], odd
    assert fake.requests == []


@pytest.mark.asyncio
async def test_routes_need_a_login_and_hosts_read_and_there_is_nothing_to_write(client, db_session, test_settings):
    from nodvard_deck.core import security
    from nodvard_deck.models import Role, RolePermission, User

    headers, fake = await _enable(client, db_session, test_settings)
    await _configure(client, headers, _connection())
    for path in ("/overview", "/widgets/status"):
        assert (await client.get(f"{API}{path}")).status_code == 401, path
    assert fake.requests == []

    roles = {r["name"]: r["id"] for r in (await client.get("/api/v1/roles", headers=headers)).json()}
    created = await client.post(
        "/api/v1/users", json={"username": "gast", "password": "gast-passwort-1", "role_ids": [roles["viewer"]]}, headers=headers,
    )
    assert created.status_code == 201, created.text
    login = await client.post("/api/v1/auth/login", json={"username": "gast", "password": "gast-passwort-1"})
    viewer = {"Authorization": f"Bearer {login.json()['access_token']}"}
    assert (await client.get(f"{API}/overview", headers=viewer)).status_code == 200
    assert (await client.get(f"{API}/widgets/status", headers=viewer)).status_code == 200

    # Ein Konto ohne `hosts.read` bekommt 403 und löst keine Abfrage aus.
    custom = Role(name="rolle-ohne-hosts", permissions=[RolePermission(permission="notifications.read")])
    db_session.add(custom)
    user = User(username="ohnehosts", password_hash=security.hash_password("ohne-hosts-1"), is_active=True)
    user.roles.append(custom)
    db_session.add(user)
    await db_session.commit()
    login = await client.post("/api/v1/auth/login", json={"username": "ohnehosts", "password": "ohne-hosts-1"})
    assert login.status_code == 200, login.text
    nobody = {"Authorization": f"Bearer {login.json()['access_token']}"}
    before = len(fake.requests)
    for path in ("/overview", "/widgets/status", "/overview?refresh=true"):
        assert (await client.get(f"{API}{path}", headers=nobody)).status_code == 403, path
    assert len(fake.requests) == before

    # Nur lesend: es gibt nichts, was man aufrufen oder vorschlagen könnte.
    for method in ("post", "put", "delete", "patch"):
        res = await getattr(client, method)(f"{API}/overview", headers=headers)
        assert res.status_code in (404, 405), (method, res.status_code)


def test_openapi_describes_the_overview_with_typed_fields():
    from nodvard_deck_ext_jellyfin.models import Overview

    schema = Overview.model_json_schema()
    assert set(schema["properties"]) == {"connections", "summary"}
    assert set(schema["$defs"]) >= {"Connection", "LatestItem", "LibraryCounts", "Playback", "Summary"}
    assert set(schema["$defs"]["Connection"]["properties"]) == {
        "name", "url", "state", "message", "server_name", "version", "playback_count", "transcoding_count", "playbacks", "counts", "latest", "problems",
    }
    media = {"title", "kind", "series", "season", "episode", "artist", "year"}
    assert set(schema["$defs"]["Playback"]["properties"]) == media | {"user", "device", "client", "play_method", "transcoding", "progress_percent", "paused"}
    assert set(schema["$defs"]["LatestItem"]["properties"]) == media | {"added_at"}
    assert set(schema["$defs"]["LibraryCounts"]["properties"]) == {
        "movies", "series", "episodes", "albums", "songs", "music_videos", "box_sets", "books",
    }
    assert set(schema["$defs"]["Summary"]["properties"]) == {"connections", "playing", "transcoding"}


@pytest.mark.asyncio
async def test_openapi_of_the_running_app_lists_the_route_with_its_model(client, db_session, test_settings):
    headers, _ = await _enable(client, db_session, test_settings)
    # Außerhalb des Entwicklungsmodus gibt es /openapi.json nicht, die Beschreibung liefert der Kern angemeldet.
    paths = (await client.get("/api/v1/system/openapi.json", headers=headers)).json()["paths"]
    path = paths[f"{API}/overview"]["get"]
    assert path["responses"]["200"]["content"]["application/json"]["schema"]["$ref"].endswith("/Overview")
    assert [p["name"] for p in path["parameters"]] == ["refresh"]
    assert set(paths[f"{API}/overview"]) == {"get"} and set(paths[f"{API}/widgets/status"]) == {"get"}


@pytest.mark.asyncio
async def test_testing_the_connection_checks_every_connection_with_the_system_info(client, db_session, test_settings):
    headers, fake = await _enable(client, db_session, test_settings)
    await _configure(client, headers, _connection("eins"), _connection("zwei", url="http://zwei.example.com:8096"))
    health = await _health()
    assert health.healthy is True and health.message == "eins: in Ordnung; zwei: in Ordnung"
    assert sorted(fake.paths()) == ["/System/Info", "/System/Info"], "nur die Erreichbarkeit und der Schlüssel, keine Listen"
    assert {r.headers["Authorization"] for r in fake.requests} == {AUTH_HEADER}
    assert health.details == {"eins": {"healthy": True}, "zwei": {"healthy": True}}

    # Durch die echte Route „Verbindung testen“.
    tested = await client.post(f"/api/v1/extensions/{EXT}/test", headers=headers)
    assert tested.status_code == 200, tested.text
    assert tested.json()["ok"] is True and tested.json()["message"] == "Alle 2 Verbindungen funktionieren."
    assert KEY not in tested.text


@pytest.mark.asyncio
async def test_testing_the_connection_names_each_problem_with_a_fixed_sentence(client, db_session, test_settings):
    headers, fake = await _enable(client, db_session, test_settings)
    await _configure(
        client, headers, _connection("gut"), _connection("alt", url="http://alt.example.com:8096"),
        _connection("kein-key", url="http://k.example.com:8096"), key=None,
    )
    for name in ("gut", "alt"):
        res = await client.put(f"/api/v1/extensions/{EXT}/secrets", json={"current_password": "correct-horse-battery", "label": f"jellyfin-key:{name}", "value": KEY}, headers=headers)
        assert res.status_code == 204
    fake.overrides["/System/Info"] = lambda request: (
        httpx.Response(401, text="no") if request.url.host == "alt.example.com" else httpx.Response(200, json=fake.info)
    )
    health = await _health()
    assert health.healthy is False
    assert health.details["gut"] == {"healthy": True}
    assert health.details["alt"]["healthy"] is False and "API-Schlüssel wurde abgelehnt" in health.details["alt"]["error"]
    assert health.details["kein-key"]["error"].startswith("Für kein-key fehlt der API-Schlüssel.")
    assert all(d["verbatim"] is True for d in health.details.values() if not d["healthy"])
    assert [r.url.host for r in fake.requests if r.url.host == "k.example.com"] == [], "ohne Schlüssel keine Anfrage"

    tested = await client.post(f"/api/v1/extensions/{EXT}/test", headers=headers)
    body = tested.json()
    assert body["ok"] is False and body["message"] == "2 von 3 Verbindungen funktionieren nicht – Einzelheiten unten."
    by_name = {d["name"]: d for d in body["details"]}
    assert by_name["gut"]["ok"] is True
    assert by_name["alt"]["message"].startswith("Jellyfin „alt“: Der API-Schlüssel wurde abgelehnt (HTTP 401).")
    assert KEY not in tested.text


@pytest.mark.asyncio
async def test_testing_the_connection_survives_surprises(client, db_session, test_settings):
    headers, fake = await _enable(client, db_session, test_settings)
    await _configure(client, headers, _connection())
    fake.overrides["/System/Info"] = lambda request: httpx.Response(200, text="<html>Anmelden</html>")
    health = await _health()
    assert health.healthy is False and "nicht das erwartete Format" in health.details["jf"]["error"]

    service = _service()

    async def broken(cfg):
        raise RuntimeError("innerer Fehler " + KEY)

    service._test_one = broken
    health = await _health()
    assert health.healthy is False
    assert KEY not in health.message


@pytest.mark.asyncio
async def test_each_connection_is_suggested_as_an_app_without_any_request(client, db_session, test_settings):
    headers, fake = await _enable(client, db_session, test_settings)
    assert (await client.get("/api/v1/apps/suggestions", headers=headers)).json()["suggestions"] == []

    await _configure(client, headers, _connection(url="http://203.0.113.20:8096"), key=None)
    res = await client.get("/api/v1/apps/suggestions", headers=headers)
    assert res.status_code == 200, res.text
    assert res.json() == {
        "suggestions": [{"name": "Jellyfin", "url": "http://203.0.113.20:8096", "source": "Jellyfin", "host": None, "service_id": None}],
        "errors": [],
    }

    await _configure(client, headers, _connection("haus", url="http://203.0.113.20:8096"), _connection("ferien", url="https://ferien.example.com"), key=None)
    suggestions = (await client.get("/api/v1/apps/suggestions", headers=headers)).json()["suggestions"]
    assert [(s["name"], s["url"]) for s in suggestions] == [
        ("Jellyfin ferien", "https://ferien.example.com"), ("Jellyfin haus", "http://203.0.113.20:8096"),
    ]
    assert fake.requests == [], "ein Vorschlag liest weder den Schlüssel noch ruft er Jellyfin auf"


@pytest.mark.asyncio
async def test_unusable_entries_are_not_suggested(client, db_session, test_settings):
    headers, _ = await _enable(client, db_session, test_settings)
    loaded = get_extension_runtime().loaded[EXT]
    await loaded.ctx.settings.set({"connections": [
        {"name": "ok", "base_url": BASE},
        {"name": "pw", "base_url": "http://nutzer:" + "passwort@jellyfin.example.com:8096"},
        {"name": "leer", "base_url": ""},
    ]})
    suggestions = (await client.get("/api/v1/apps/suggestions", headers=headers)).json()["suggestions"]
    assert [(s["name"], s["url"]) for s in suggestions] == [("Jellyfin", BASE)]
    assert "passwort" not in json.dumps(suggestions)


def test_only_get_requests_exist_in_the_client():
    source = REPO_EXTENSIONS_DIR / "jellyfin" / "src" / "nodvard_deck_ext_jellyfin"
    text = "".join(p.read_text(encoding="utf-8") for p in source.glob("*.py"))
    assert not re.search(r"\.(post|put|patch|delete|request)\(", text)
    assert not re.search(r"""["'](POST|PUT|PATCH|DELETE)["']""", text)
    assert text.count('"GET"') == 1, "genau eine Stelle schickt eine Anfrage"
