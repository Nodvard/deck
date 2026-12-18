"""nextcloud-Extension -- die zweite echte Vendor-Extension nach proxmox.
Getestet gegen einen echten, lokal laufenden
WebDAV-Mock (echtes HTTP auf einem echten TCP-Port, kein `respx`/Monkeypatch von
`httpx`) -- dasselbe Prinzip wie `test_ext_proxmox.py`.
"""

from __future__ import annotations

import asyncio
import gzip
import ipaddress
import socket
import sys
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
import uvicorn
from fastapi import FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import Response as RawResponse
from nodvard_sdk.errors import FileSearchIncomplete

from nodvard_deck.ext import context
from nodvard_deck.ext.runtime import get_extension_runtime
from nodvard_deck.models import ExtensionRecord
from nodvard_deck.services import extensions as extensions_service

from extension_test_support import enable_module

REPO_EXTENSIONS_DIR = Path(__file__).resolve().parents[2] / "extensions"
_USERNAME = "alice"
_PASSWORD = "app-password-123"
_EXPECTED_AUTH = "Basic " + __import__("base64").b64encode(f"{_USERNAME}:{_PASSWORD}".encode()).decode()


@pytest.fixture(autouse=True)
def _cleanup_sys_path():
    before = list(sys.path)
    yield
    sys.path[:] = before
    for name in list(sys.modules):
        if name.startswith(("nodvard_deck_ext_", "lattice_ext_")):
            del sys.modules[name]


@pytest.fixture
def webdav_modules(monkeypatch):
    monkeypatch.syspath_prepend(str(REPO_EXTENSIONS_DIR / "nextcloud" / "src"))
    from nodvard_deck_ext_nextcloud import capabilities, config, connector

    return capabilities, config, connector


def _webdav_http(monkeypatch, respond):
    monkeypatch.setattr(context, "_direct_transport", lambda *args, **kwargs: httpx.MockTransport(respond))
    permissions = ["net.outbound"]
    return context.HttpHandle(context._PermissionChecker("nextcloud", permissions), permissions)


@pytest.mark.asyncio
@pytest.mark.parametrize("encoding", ["gzip", "identity, gzip"])
async def test_webdav_rejects_encoded_file_responses_before_reading(monkeypatch, webdav_modules, encoding):
    _, _, dav = webdav_modules
    requests = []
    read = False

    async def body():
        nonlocal read
        read = True
        yield b""

    def respond(request):
        requests.append(request)
        return httpx.Response(206, headers={"Content-Encoding": encoding}, content=body())

    http = _webdav_http(monkeypatch, respond)
    connector = dav.NextcloudConnector(
        SimpleNamespace(http=http), base_url="https://cloud.example.com", username=_USERNAME, password=_PASSWORD,
    )
    try:
        with pytest.raises(dav.WebDavError, match="komprimiert"):
            async with connector.open_read("/notes.txt", offset=1) as response:
                async for _ in response.aiter_bytes():
                    pass
        (request,) = requests
        assert request.headers["Accept-Encoding"] == "identity"
        assert request.headers["Range"] == "bytes=1-"
        assert not read
    finally:
        await http.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["list_children", "stat_one"])
async def test_webdav_stops_reading_metadata_at_its_own_limit(monkeypatch, webdav_modules, method):
    _, _, dav = webdav_modules
    monkeypatch.setattr(dav, "_MAX_PROPFIND_BYTES", 64, raising=False)
    read = []

    async def body():
        for chunk in (b" " * 64, b" ", b'<d:multistatus xmlns:d="DAV:"/>'):
            read.append(chunk)
            yield chunk

    def respond(request):
        assert request.method == "PROPFIND"
        assert request.headers["Depth"] == ("1" if method == "list_children" else "0")
        return httpx.Response(207, content=body())

    http = _webdav_http(monkeypatch, respond)
    try:
        connector = dav.NextcloudConnector(
            SimpleNamespace(http=http), base_url="https://cloud.example.com", username=_USERNAME, password=_PASSWORD,
        )
        with pytest.raises(dav.WebDavError, match="zu groß"):
            await getattr(connector, method)("/")
    finally:
        await http.aclose()
    assert list(map(len, read)) == [64, 1]


@pytest.mark.asyncio
async def test_webdav_provider_caps_concurrent_metadata_responses(monkeypatch, webdav_modules):
    capabilities, config, dav = webdav_modules
    release = asyncio.Event()
    all_started = asyncio.Event()
    started = 0
    receiving = 0
    peak_receiving = 0
    count = 8

    async def body():
        nonlocal receiving, peak_receiving
        receiving += 1
        peak_receiving = max(peak_receiving, receiving)
        try:
            await release.wait()
            yield b'<d:multistatus xmlns:d="DAV:"/>'
        finally:
            receiving -= 1

    http = _webdav_http(monkeypatch, lambda request: httpx.Response(207, content=body()))
    ctx = SimpleNamespace(http=http)

    async def build_connector(ctx):
        return dav.NextcloudConnector(ctx, base_url="https://cloud.example.com", username=_USERNAME, password=_PASSWORD)

    monkeypatch.setattr(config, "build_connector", build_connector)
    provider = capabilities.NextcloudFileSourceProvider(ctx)
    sources = [source for _ in range(2) for source in await provider.file_sources()]

    async def list_dir(index):
        nonlocal started
        started += 1
        if started == count:
            all_started.set()
        return await sources[index % len(sources)].list_dir(PurePosixPath(f"/docs{index}"))

    tasks = [asyncio.create_task(list_dir(index)) for index in range(count)]
    try:
        await asyncio.wait_for(all_started.wait(), timeout=2)
        release.set()
        pages = await asyncio.wait_for(asyncio.gather(*tasks), timeout=2)
        assert [page.items for page in pages] == [[]] * count
        assert peak_receiving == 4
    finally:
        release.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        await http.aclose()


@pytest.mark.asyncio
async def test_webdav_uploads_leave_metadata_slots_free(monkeypatch, webdav_modules):
    capabilities, _, dav = webdav_modules
    count = capabilities._MAX_CONCURRENT_PROPFIND
    all_started = asyncio.Event()
    release = asyncio.Event()
    started = 0

    async def body():
        nonlocal started
        started += 1
        if started == count:
            all_started.set()
        await release.wait()
        yield b"test"

    def respond(request):
        if request.method == "PUT":
            assert request.content == b"test"
            return httpx.Response(201)
        assert request.method == "PROPFIND"
        href = request.url.path
        if request.headers["Depth"] == "1":
            href = f"{href.rstrip('/')}/notes.txt"
        return httpx.Response(207, content=(
            f'<d:multistatus xmlns:d="DAV:"><d:response><d:href>{href}</d:href>'
            '<d:propstat><d:prop><d:resourcetype/></d:prop></d:propstat></d:response></d:multistatus>'
        ).encode())

    http = _webdav_http(monkeypatch, respond)
    ctx = SimpleNamespace(http=http)
    connector = dav.NextcloudConnector(ctx, base_url="https://cloud.example.com", username=_USERNAME, password=_PASSWORD)
    source = capabilities.NextcloudFileSource(ctx, connector)
    paths = [PurePosixPath(f"/upload-{i}.txt") for i in range(count)]
    tasks = [asyncio.create_task(source.open_write(path, body())) for path in paths]
    try:
        await asyncio.wait_for(all_started.wait(), timeout=2)
        with monkeypatch.context() as patch:
            patch.setattr(capabilities, "_METADATA_SLOT_TIMEOUT_S", 0)
            page = await source.list_dir(PurePosixPath("/"))
        assert [entry.path for entry in page.items] == ["/notes.txt"]
        release.set()
        entries = await asyncio.wait_for(asyncio.gather(*tasks), timeout=2)
        assert [entry.path for entry in entries] == list(map(str, paths))
    finally:
        release.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        await http.aclose()


@pytest.mark.asyncio
async def test_webdav_metadata_has_a_total_deadline(monkeypatch, webdav_modules):
    capabilities, _, dav = webdav_modules
    monkeypatch.setattr(dav, "_PROPFIND_TIMEOUT_S", 0.05, raising=False)
    closed = asyncio.Event()

    async def body():
        try:
            await asyncio.Future()
        finally:
            closed.set()
        yield b""

    def respond(request):
        if request.url.path.endswith("/slow"):
            return httpx.Response(207, content=body())
        return httpx.Response(207, content=b'<d:multistatus xmlns:d="DAV:"/>')

    http = _webdav_http(monkeypatch, respond)
    ctx = SimpleNamespace(http=http)
    connector = dav.NextcloudConnector(ctx, base_url="https://cloud.example.com", username=_USERNAME, password=_PASSWORD)
    slots = asyncio.Semaphore(1)
    source = capabilities.NextcloudFileSource(ctx, connector, metadata_slots=slots)
    try:
        with pytest.raises(dav.WebDavError, match="Zeitüberschreitung"):
            await asyncio.wait_for(source.list_dir(PurePosixPath("/slow")), timeout=1)
        assert closed.is_set()
        assert not slots.locked()
        assert (await source.list_dir(PurePosixPath("/fast"))).items == []
    finally:
        await http.aclose()


@pytest.mark.asyncio
async def test_webdav_metadata_slot_wait_has_a_deadline(monkeypatch, webdav_modules):
    capabilities, _, dav = webdav_modules
    monkeypatch.setattr(capabilities, "_METADATA_SLOT_TIMEOUT_S", 0, raising=False)
    http = _webdav_http(monkeypatch, lambda request: httpx.Response(207, content=b'<d:multistatus xmlns:d="DAV:"/>'))
    ctx = SimpleNamespace(http=http)
    connector = dav.NextcloudConnector(ctx, base_url="https://cloud.example.com", username=_USERNAME, password=_PASSWORD)
    slots = asyncio.Semaphore(1)
    source = capabilities.NextcloudFileSource(ctx, connector, metadata_slots=slots)
    try:
        async with slots:
            with pytest.raises(dav.WebDavError, match="Zu viele"):
                await asyncio.wait_for(source.stat(PurePosixPath("/")), timeout=1)
            assert slots.locked()
        assert (await source.list_dir(PurePosixPath("/"))).items == []
    finally:
        await http.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["PUT", "MKCOL", "MOVE"])
async def test_webdav_write_outcome_when_metadata_slots_are_busy(monkeypatch, webdav_modules, method):
    capabilities, _, dav = webdav_modules
    monkeypatch.setattr(capabilities, "_METADATA_SLOT_TIMEOUT_S", 0)
    methods = []
    path = PurePosixPath("/target")
    original = PurePosixPath("/original")

    def respond(request):
        methods.append(request.method)
        if request.method != "PROPFIND":
            return httpx.Response(201)
        return httpx.Response(207, content=(
            f'<d:multistatus xmlns:d="DAV:"><d:response><d:href>{request.url.path}</d:href>'
            '<d:propstat><d:prop><d:resourcetype/></d:prop></d:propstat></d:response></d:multistatus>'
        ).encode())

    async def upload_body():
        yield b"test"

    http = _webdav_http(monkeypatch, respond)
    ctx = SimpleNamespace(http=http)
    connector = dav.NextcloudConnector(ctx, base_url="https://cloud.example.com", username=_USERNAME, password=_PASSWORD)
    slots = asyncio.Semaphore(1)
    source = capabilities.NextcloudFileSource(ctx, connector, metadata_slots=slots)

    async def change():
        if method == "PUT":
            return await source.open_write(path, upload_body())
        if method == "MKCOL":
            return await source.mkdir(path)
        return await source.rename(original, path)

    try:
        async with slots:
            entry = await asyncio.wait_for(change(), timeout=1)
            assert entry.path == str(path)
            assert entry.is_dir is (method == "MKCOL")
            assert methods == [method]
        methods.clear()
        assert (await asyncio.wait_for(change(), timeout=1)).path == str(path)
        assert methods == (["PROPFIND", method] if method == "MOVE" else [method, "PROPFIND"])
        assert not slots.locked()
    finally:
        await http.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("deadline", ["slot", "request", "transport"])
async def test_nextcloud_marks_timed_out_search_listings_incomplete(monkeypatch, webdav_modules, deadline):
    capabilities, _, dav = webdav_modules
    monkeypatch.setattr(capabilities, "_METADATA_SLOT_TIMEOUT_S", 0)
    if deadline == "request":
        monkeypatch.setattr(dav, "_PROPFIND_TIMEOUT_S", 0)

    async def respond(request):
        assert request.method == "PROPFIND"
        if deadline == "transport":
            raise httpx.ReadTimeout("Ordnerliste", request=request)
        if deadline == "request":
            await asyncio.Future()
        pytest.fail("Ohne freien Platz darf kein PROPFIND starten.")

    http = _webdav_http(monkeypatch, respond)
    ctx = SimpleNamespace(http=http)
    connector = dav.NextcloudConnector(ctx, base_url="https://cloud.example.com", username=_USERNAME, password=_PASSWORD)
    source = capabilities.NextcloudFileSource(ctx, connector, metadata_slots=asyncio.Semaphore(0 if deadline == "slot" else 1))

    async def search():
        return [entry async for entry in source.search("notes", root=PurePosixPath("/"))]

    try:
        with pytest.raises(FileSearchIncomplete):
            await asyncio.wait_for(search(), timeout=1)
    finally:
        await http.aclose()


def _norm(path: str) -> str:
    return "/" + path.strip("/")


def _build_mock_webdav_app() -> tuple[FastAPI, dict]:
    """Ein In-Memory-Dateisystem hinter einer minimalen, aber echten WebDAV-API --
    echtes PROPFIND-Multistatus-XML, echte Basic-Auth-Pruefung, echter Zustand
    (PUT/MKCOL/DELETE/MOVE aendern wirklich das In-Memory-Dateisystem)."""
    state: dict = {
        "fs": {
            "/": {"is_dir": True},
            "/docs": {"is_dir": True},
            "/docs/notes.txt": {"is_dir": False, "content": b"hello world", "mime": "text/plain"},
            # Nur fuer den Such-Test gebraucht (search.py): ein tieferer
            # Baum, damit eine ECHTE Breitensuche (mehr als eine Ebene) etwas zu tun
            # hat -- die anderen Tests in dieser Datei pruefen "/docs" per Teilmenge/
            # `next(...)`, nicht per exaktem Vergleich der Wurzel, bleiben also
            # unberuehrt.
            "/photos": {"is_dir": True},
            "/photos/vacation": {"is_dir": True},
            "/photos/vacation/beach.jpg": {"is_dir": False, "content": b"jpegbytes", "mime": "image/jpeg"},
            # Nur fuer den Volltextsuche-Test gebraucht: "quetzalcoatl"
            # steht NUR im Inhalt, nie im Dateinamen -- ein Treffer hier beweist, dass
            # search() tatsaechlich Dateiinhalte liest, nicht nur Namen vergleicht.
            "/photos/journal.log": {"is_dir": False, "content": b"Sah heute eine quetzalcoatl-Statue.", "mime": "text/plain"},
            # Dasselbe Wort auch im Inhalt einer BINAEREN Datei -- darf NICHT gefunden
            # werden (_looks_like_text() muss image/pdf ausschliessen, sonst wuerde
            # dieser Test das Gegenteil beweisen).
            "/photos/receipt.pdf": {"is_dir": False, "content": b"pdfbytes quetzalcoatl", "mime": "application/pdf"},
        },
        "calls": [],
        "unavailable_stats": set(),
        "unavailable_listings": set(),
        "unconfirmed_uploads": set(),
    }
    app = FastAPI()

    def _check_auth(authorization: str | None = Header(default=None)) -> None:
        if authorization != _EXPECTED_AUTH:
            raise HTTPException(status_code=401, detail="Ungueltige Basic-Auth.")

    def _prefix(path: str) -> str:
        return f"/remote.php/dav/files/{_USERNAME}{path}"

    def _direct_children(path: str) -> list[str]:
        base = path.rstrip("/")
        out = []
        for p in state["fs"]:
            if p == path:
                continue
            parent = p.rsplit("/", 1)[0] or "/"
            if parent == (base or "/"):
                out.append(p)
        return out

    def _entry_xml(path: str) -> str:
        entry = state["fs"][path]
        href = _prefix(path) + ("/" if entry["is_dir"] and path != "/" else "")
        if entry["is_dir"]:
            return f"<d:response><d:href>{href}</d:href><d:propstat><d:prop><d:resourcetype><d:collection/></d:resourcetype></d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>"
        size = len(entry["content"])
        mime = entry["mime"]
        return (
            f"<d:response><d:href>{href}</d:href><d:propstat><d:prop><d:resourcetype/>"
            f"<d:getcontentlength>{size}</d:getcontentlength><d:getcontenttype>{mime}</d:getcontenttype>"
            "</d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>"
        )

    @app.api_route("/remote.php/dav/files/{username}/{path:path}", methods=["PROPFIND"])
    async def propfind(username: str, path: str, depth: str = Header(default="1", alias="depth"), _: None = Depends_check(_check_auth)) -> Response:
        p = _norm(path)
        state["calls"].append(("PROPFIND", p, depth))
        if p in state.get("unreadable", set()):
            raise HTTPException(status_code=403, detail="Gesperrt.")
        if (depth == "0" and p in state["unavailable_stats"]) or (depth == "1" and p in state["unavailable_listings"]):
            return RawResponse(status_code=504)
        if p not in state["fs"]:
            raise HTTPException(status_code=404, detail="Nicht gefunden.")
        parts = [_entry_xml(p)]
        if depth == "1" and state["fs"][p]["is_dir"]:
            for child in _direct_children(p) + state.get("extra_children", {}).get(p, []):
                parts.append(_entry_xml(child))
        body = '<?xml version="1.0"?><d:multistatus xmlns:d="DAV:">' + "".join(parts) + "</d:multistatus>"
        return RawResponse(content=body, media_type="application/xml", status_code=207)

    @app.get("/remote.php/dav/files/{username}/{path:path}")
    async def get_file(username: str, path: str, _: None = Depends_check(_check_auth)) -> Response:
        p = _norm(path)
        entry = state["fs"].get(p)
        if entry is None or entry["is_dir"]:
            raise HTTPException(status_code=404, detail="Nicht gefunden.")
        if entry.get("redirect_to"):  # nur Tests: PROPFIND kennt die Datei, das Lesen wird umgeleitet
            return RawResponse(status_code=302, headers={"Location": entry["redirect_to"]})
        if entry.get("gzip"):
            return RawResponse(
                content=gzip.compress(entry["content"]), media_type=entry["mime"], headers={"Content-Encoding": "gzip"},
            )
        return RawResponse(content=entry["content"], media_type=entry["mime"])

    @app.put("/remote.php/dav/files/{username}/{path:path}")
    async def put_file(username: str, path: str, request: Request, _: None = Depends_check(_check_auth)) -> Response:
        p = _norm(path)
        content = await request.body()
        state["calls"].append(("PUT", p))
        if p in state["unconfirmed_uploads"]:
            return RawResponse(status_code=202)
        state["fs"][p] = {"is_dir": False, "content": content, "mime": "application/octet-stream"}
        return RawResponse(status_code=201)

    @app.api_route("/remote.php/dav/files/{username}/{path:path}", methods=["MKCOL"])
    async def mkcol(username: str, path: str, _: None = Depends_check(_check_auth)) -> Response:
        p = _norm(path)
        state["fs"][p] = {"is_dir": True}
        state["calls"].append(("MKCOL", p))
        return RawResponse(status_code=201)

    @app.delete("/remote.php/dav/files/{username}/{path:path}")
    async def delete_entry(username: str, path: str, _: None = Depends_check(_check_auth)) -> Response:
        p = _norm(path)
        for key in [k for k in state["fs"] if k == p or k.startswith(p.rstrip("/") + "/")]:
            del state["fs"][key]
        state["calls"].append(("DELETE", p))
        return RawResponse(status_code=204)

    @app.api_route("/remote.php/dav/files/{username}/{path:path}", methods=["MOVE"])
    async def move_entry(
        username: str, path: str, destination: str = Header(alias="destination"), _: None = Depends_check(_check_auth)
    ) -> Response:
        src = _norm(path)
        dst_path = destination.split(f"/remote.php/dav/files/{username}", 1)[-1]
        dst = _norm(dst_path)
        state["fs"][dst] = state["fs"].pop(src)
        state["calls"].append(("MOVE", src, dst))
        return RawResponse(status_code=201)

    return app, state


def Depends_check(fn):  # noqa: N802 - liest sich wie Depends(...) am Aufrufort
    from fastapi import Depends

    return Depends(fn)


@pytest_asyncio.fixture
async def mock_webdav():
    app, state = _build_mock_webdav_app()

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()

    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", lifespan="off")
    server = uvicorn.Server(config)
    serve_task = asyncio.ensure_future(server.serve())
    for _ in range(200):
        if server.started:
            break
        await asyncio.sleep(0.01)

    try:
        yield f"http://127.0.0.1:{port}", state
    finally:
        server.should_exit = True
        await serve_task


async def _bootstrap_owner(client, username="owner1", password="correct-horse-battery"):
    await client.post("/api/v1/auth/bootstrap", json={"username": username, "password": password, "setup_code": "TEST-CODE-2345"})
    login = await client.post("/api/v1/auth/login", json={"username": username, "password": password})
    assert login.status_code == 200, login.text
    return login.json()["access_token"]


def _auth_header(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


async def _setup_nextcloud(
    client, db_session, test_settings, base_url: str, *, extra_settings: dict | None = None
) -> str:
    test_settings.extensions_dir = REPO_EXTENSIONS_DIR
    await extensions_service.discover_and_sync(db_session, test_settings)

    token = await _bootstrap_owner(client)
    enabled = await enable_module(client, "/api/v1/extensions/nextcloud/enable", headers=_auth_header(token))
    assert enabled.status_code == 200, enabled.text

    record = await db_session.get(ExtensionRecord, "nextcloud")
    record.settings = {"base_url": base_url, "username": _USERNAME, **(extra_settings or {})}
    await db_session.flush()

    token_resp = await client.post(
        "/api/v1/ext/nextcloud/token", json={"value": _PASSWORD}, headers=_auth_header(token)
    )
    assert token_resp.status_code == 204, token_resp.text
    return token


@pytest.mark.asyncio
async def test_webdav_reads_the_current_app_password(client, db_session, test_settings, mock_webdav):
    base_url, _state = mock_webdav
    headers = _auth_header(await _setup_nextcloud(client, db_session, test_settings, base_url))
    from nodvard_deck_ext_nextcloud.config import build_connector
    from nodvard_deck_ext_nextcloud.connector import WebDavError

    ctx = get_extension_runtime().loaded["nextcloud"].ctx

    async def listing():
        connector = await build_connector(ctx)
        assert connector is not None
        return await connector.list_children("/docs")

    assert await listing()
    for value in ("falsch", _PASSWORD):
        saved = await client.put("/api/v1/extensions/nextcloud/secrets", headers=headers, json={
            "label": "nextcloud-app-password", "value": value, "current_password": "correct-horse-battery",
        })
        assert saved.status_code == 204, saved.text
        if value == "falsch":
            with pytest.raises(WebDavError):
                await listing()
        else:
            assert await listing()


@pytest.mark.asyncio
async def test_nextcloud_appears_as_a_file_source_over_the_real_files_api(client, db_session, test_settings, mock_webdav):
    base_url, _state = mock_webdav
    token = await _setup_nextcloud(client, db_session, test_settings, base_url)

    sources = await client.get("/api/v1/files/sources", headers=_auth_header(token))
    assert sources.status_code == 200, sources.text
    by_id = {s["source_id"]: s for s in sources.json()}
    assert "nextcloud" in by_id
    assert by_id["nextcloud"]["caps"]["write"] is True


async def _role_token(client, db_session, username: str, role: str) -> dict:
    from nodvard_deck.core import security
    from nodvard_deck.models import User
    from nodvard_deck.services import auth as auth_service

    roles = await auth_service.ensure_builtin_roles(db_session)
    user = User(username=username, password_hash=security.hash_password(_PASSWORD), is_active=True)
    user.roles.append(roles[role])
    db_session.add(user)
    await db_session.commit()
    login = await client.post("/api/v1/auth/login", json={"username": username, "password": _PASSWORD})
    assert login.status_code == 200, login.text
    return _auth_header(login.json()["access_token"])


@pytest.mark.asyncio
async def test_nextcloud_files_are_only_for_admins_and_every_access_is_logged(
    client, db_session, test_settings, mock_webdav
):
    """Die Quelle arbeitet mit dem Nextcloud-Konto: Viewer und Operator sehen sie nicht und kommen nicht an die
    Dateien, der Owner schon; Verweigern und Herunterladen stehen im Protokoll."""
    from nodvard_deck.services import audit as audit_service

    base_url, _state = mock_webdav
    owner = _auth_header(await _setup_nextcloud(client, db_session, test_settings, base_url))

    for name, role in (("gast", "viewer"), ("bedienung", "operator")):
        headers = await _role_token(client, db_session, name, role)
        sources = await client.get("/api/v1/files/sources", headers=headers)
        assert "nextcloud" not in {s["source_id"] for s in sources.json()}
        download = await client.get("/api/v1/files/nextcloud/download?path=/docs/notes.txt", headers=headers)
        assert download.status_code == 403
        assert "files.nextcloud" in download.json()["detail"]
        removed = await client.post("/api/v1/files/nextcloud/remove", json={"path": "/docs/notes.txt"}, headers=headers)
        assert removed.status_code == 403

    download = await client.get("/api/v1/files/nextcloud/download?path=/docs/notes.txt", headers=owner)
    assert download.content == b"hello world"
    entries = [
        (e.action, e.outcome) for e in await audit_service.list_entries(db_session, target_id="nextcloud")
        if e.action.startswith("files.")
    ]
    assert sorted(entries) == sorted([("files.access", "denied")] * 3 + [("files.download", "success")])


@pytest.mark.asyncio
async def test_nextcloud_list_stat_download_over_the_real_files_api(client, db_session, test_settings, mock_webdav):
    base_url, state = mock_webdav
    token = await _setup_nextcloud(client, db_session, test_settings, base_url)
    headers = _auth_header(token)

    listing = await client.get("/api/v1/files/nextcloud/list?path=/docs", headers=headers)
    assert listing.status_code == 200, listing.text
    names = {item["name"] for item in listing.json()["items"]}
    assert names == {"notes.txt"}

    stat = await client.get("/api/v1/files/nextcloud/stat?path=/docs/notes.txt", headers=headers)
    assert stat.status_code == 200, stat.text
    assert stat.json()["size"] == len(b"hello world")

    download = await client.get("/api/v1/files/nextcloud/download?path=/docs/notes.txt", headers=headers)
    assert download.status_code == 200
    assert download.content == b"hello world"


@pytest.mark.asyncio
async def test_nextcloud_files_work_with_a_page_address_copied_from_the_browser(
    client, db_session, test_settings, mock_webdav
):
    base_url, _state = mock_webdav
    token = await _setup_nextcloud(client, db_session, test_settings, f"{base_url}/index.php/apps/files/")

    listing = await client.get("/api/v1/files/nextcloud/list?path=/docs", headers=_auth_header(token))

    assert listing.status_code == 200, listing.text
    assert {item["name"] for item in listing.json()["items"]} == {"notes.txt"}


@pytest.mark.asyncio
async def test_nextcloud_download_that_is_redirected_is_an_error_and_not_an_empty_file(
    client, db_session, test_settings, mock_webdav
):
    """PROPFIND kennt die Datei (`stat` klappt), das Lesen antwortet aber mit einer Weiterleitung: der
    Dateimanager meldet einen Fehler statt eines 200 mit leerem Koerper. Dem Ziel der Weiterleitung wird nicht
    gefolgt, es steht auch nicht im Text."""
    base_url, state = mock_webdav
    token = await _setup_nextcloud(client, db_session, test_settings, base_url)
    headers = _auth_header(token)
    state["fs"]["/docs/umleitung.txt"] = {
        "is_dir": False, "content": b"", "mime": "text/plain", "redirect_to": "http://127.0.0.1:9/anderswo",
    }

    download = await client.get("/api/v1/files/nextcloud/download?path=/docs/umleitung.txt", headers=headers)

    assert download.status_code == 502, download.text
    detail = download.json()["detail"]
    assert "auf eine andere Adresse um (HTTP 302)" in detail, detail
    assert "anderswo" not in detail


@pytest.mark.asyncio
async def test_nextcloud_paths_leaving_the_file_area_are_rejected_over_the_real_files_api(
    client, db_session, test_settings, mock_webdav
):
    base_url, state = mock_webdav
    token = await _setup_nextcloud(client, db_session, test_settings, base_url)
    headers = _auth_header(token)
    calls_before = list(state["calls"])

    for bad in ("../../calendars/alice", "/a/../../x", "%2e%2e/%2e%2e/trashbin"):
        listing = await client.get("/api/v1/files/nextcloud/list", params={"path": bad}, headers=headers)
        assert listing.status_code == 404, (bad, listing.text)
        download = await client.get("/api/v1/files/nextcloud/download", params={"path": bad}, headers=headers)
        assert download.status_code == 404, (bad, download.text)
        removed = await client.post("/api/v1/files/nextcloud/remove", json={"path": bad}, headers=headers)
        assert removed.status_code == 404, (bad, removed.text)
        moved = await client.post(
            "/api/v1/files/nextcloud/rename", json={"src": "/docs/notes.txt", "dst": bad}, headers=headers
        )
        assert moved.status_code == 404, (bad, moved.text)

    assert state["calls"] == calls_before
    assert "/docs/notes.txt" in state["fs"]


@pytest.mark.asyncio
async def test_nextcloud_listed_entry_path_is_directly_usable_for_a_follow_up_call(
    client, db_session, test_settings, mock_webdav
):
    """Live gefunden im Boot-Test (echter Browser): ein Klick auf einen im Explorer gelisteten Ordner
    schickt GENAU den `path`, den `GET .../list` fuer diesen Eintrag zurueckgegeben
    hat, an einen erneuten `GET .../list`-Aufruf zurueck. Vor dem Fix (roher `href`
    inklusive WebDAV-Praefix statt eines logischen, wurzel-relativen Pfads) fuehrte
    das zu einem doppelt verschachtelten, nicht existierenden Pfad und einem 404 --
    dieser Test bildet exakt diese Klickfolge nach, ueber die echte HTTP-API gegen
    den echten Mock, nicht nur gegen die reine Parse-Funktion (siehe
    test_ext_nextcloud_connector.py fuer den isolierten Unit-Test)."""
    base_url, _state = mock_webdav
    token = await _setup_nextcloud(client, db_session, test_settings, base_url)
    headers = _auth_header(token)

    root_listing = await client.get("/api/v1/files/nextcloud/list?path=/", headers=headers)
    assert root_listing.status_code == 200, root_listing.text
    docs_entry = next(i for i in root_listing.json()["items"] if i["name"] == "docs")
    assert docs_entry["path"] == "/docs"  # NICHT "/remote.php/dav/files/alice/docs"

    docs_listing = await client.get(
        f"/api/v1/files/nextcloud/list?path={docs_entry['path']}", headers=headers
    )
    assert docs_listing.status_code == 200, docs_listing.text
    assert {i["name"] for i in docs_listing.json()["items"]} == {"notes.txt"}


@pytest.mark.asyncio
async def test_nextcloud_upload_mkdir_rename_remove_over_the_real_files_api(client, db_session, test_settings, mock_webdav):
    base_url, state = mock_webdav
    token = await _setup_nextcloud(client, db_session, test_settings, base_url)
    headers = _auth_header(token)

    uploaded = await client.post(
        "/api/v1/files/nextcloud/upload?path=/docs/new.txt", headers=headers, content=b"neuer inhalt"
    )
    assert uploaded.status_code == 200, uploaded.text
    assert state["fs"]["/docs/new.txt"]["content"] == b"neuer inhalt"

    made = await client.post("/api/v1/files/nextcloud/mkdir", json={"path": "/docs/sub"}, headers=headers)
    assert made.status_code == 200, made.text
    assert state["fs"]["/docs/sub"]["is_dir"] is True

    renamed = await client.post(
        "/api/v1/files/nextcloud/rename", json={"src": "/docs/new.txt", "dst": "/docs/renamed.txt"}, headers=headers
    )
    assert renamed.status_code == 200, renamed.text
    assert "/docs/renamed.txt" in state["fs"]
    assert "/docs/new.txt" not in state["fs"]

    removed = await client.post("/api/v1/files/nextcloud/remove", json={"path": "/docs/renamed.txt"}, headers=headers)
    assert removed.status_code == 200, removed.text
    assert "/docs/renamed.txt" not in state["fs"]


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["upload", "mkdir", "rename"])
@pytest.mark.parametrize("relative", [False, True])
async def test_nextcloud_confirmed_write_succeeds_when_target_stat_fails(
    client, db_session, test_settings, mock_webdav, action, relative,
):
    from nodvard_deck.services import audit as audit_service

    base_url, state = mock_webdav
    headers = _auth_header(await _setup_nextcloud(client, db_session, test_settings, base_url))
    path = "/docs/target"
    requested = path.lstrip("/") if relative else path
    state["unavailable_stats"].add(path)
    url = f"/api/v1/files/nextcloud/{action}"
    if action == "upload":
        result = await client.post(url, params={"path": requested}, headers=headers, content=b"test")
    elif action == "mkdir":
        result = await client.post(url, json={"path": requested}, headers=headers)
    else:
        state["fs"]["/docs/source"] = {"is_dir": True}
        result = await client.post(url, json={"src": "/docs/source", "dst": requested}, headers=headers)

    assert path in state["fs"]
    assert result.status_code == 200, result.text
    assert result.json()["name"] == "target"
    assert result.json()["path"] == path
    assert result.json()["is_dir"] is (action != "upload")
    if action == "upload":
        assert result.json()["size"] == len(b"test")
    entries = await audit_service.list_entries(db_session, target_id="nextcloud")
    assert [e.outcome for e in entries if e.action == f"files.{action}"] == ["success"]


@pytest.mark.asyncio
@pytest.mark.parametrize("target_stat_fails", [False, True])
async def test_nextcloud_rename_survives_failed_source_stat(client, db_session, test_settings, mock_webdav, target_stat_fails):
    base_url, state = mock_webdav
    headers = _auth_header(await _setup_nextcloud(client, db_session, test_settings, base_url))
    src, dst = "/docs/notes.txt", "/docs/moved.txt"
    state["unavailable_stats"].add(src)
    if target_stat_fails:
        state["unavailable_stats"].add(dst)

    answer = await client.post("/api/v1/files/nextcloud/rename", json={"src": src, "dst": dst}, headers=headers)

    assert answer.status_code == 200, answer.text
    assert answer.json()["path"] == dst
    assert answer.json()["size"] == (None if target_stat_fails else len(b"hello world"))
    assert src not in state["fs"]
    assert state["fs"][dst]["content"] == b"hello world"


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["DELETE", "MOVE"])
async def test_webdav_stops_reading_oversized_write_responses(monkeypatch, webdav_modules, method):
    _, _, dav = webdav_modules
    monkeypatch.setattr(dav, "_MAX_WRITE_RESPONSE_BYTES", 128, raising=False)
    consumed = []

    async def body():
        for _ in range(8):
            consumed.append(96)
            yield b" " * 96

    http = _webdav_http(monkeypatch, lambda request: httpx.Response(207, content=body()))
    connector = dav.NextcloudConnector(
        SimpleNamespace(http=http), base_url="https://cloud.example.com", username=_USERNAME, password=_PASSWORD,
    )
    try:
        with pytest.raises(dav.WebDavError, match="zu groß"):
            if method == "DELETE":
                await connector.remove("/docs")
            else:
                await connector.rename("/docs", "/target")
    finally:
        await http.aclose()
    assert consumed == [96, 96]


@pytest.mark.asyncio
@pytest.mark.parametrize("confirmed", [True, False])
async def test_nextcloud_transfer_requires_confirmed_upload(client, db_session, test_settings, mock_webdav, confirmed):
    import asyncio as _asyncio

    base_url, state = mock_webdav
    token = await _setup_nextcloud(client, db_session, test_settings, base_url)
    headers = _auth_header(token)
    target = "/docs/copy.txt"
    if not confirmed:
        state["unconfirmed_uploads"].add(target)

    transfer = await client.post(
        "/api/v1/files/transfer",
        json={"from": {"source": "nextcloud", "path": "/docs/notes.txt"}, "to": {"source": "nextcloud", "path": target}},
        headers=headers,
    )
    assert transfer.status_code == 200, transfer.text
    run_id = transfer.json()["run_id"]

    from nodvard_deck.models import JobRun

    run = await db_session.get(JobRun, run_id)
    for _ in range(100):
        await db_session.refresh(run)
        if run.status != "running":
            break
        await _asyncio.sleep(0.02)
    assert ("PUT", target) in state["calls"]
    if confirmed:
        assert run.status == "succeeded"
        assert state["fs"][target]["content"] == b"hello world"
    else:
        assert run.status == "failed"
        assert target not in state["fs"]


@pytest.mark.asyncio
async def test_nextcloud_search_marks_gateway_timeout_as_incomplete(client, db_session, test_settings, mock_webdav):
    base_url, state = mock_webdav
    headers = _auth_header(await _setup_nextcloud(client, db_session, test_settings, base_url))
    state["unavailable_listings"].add("/")

    search = await client.get("/api/v1/files/search", params={"q": "beach"}, headers=headers)

    assert search.status_code == 200, search.text
    assert search.json() == []
    assert search.headers["X-File-Search-Limited"] == "1"


@pytest.mark.asyncio
async def test_nextcloud_search_finds_a_file_two_levels_deep_over_the_real_files_api(
    client, db_session, test_settings, mock_webdav
):
    """`caps.search` war bisher `False` -- die generische Fan-out-Route
    `GET /files/search` (docs/04-API.md) existierte schon, aber keine Quelle
    beantwortete sie. Beweist die echte Breitensuche: `beach.jpg` liegt unter
    `/photos/vacation/`, zwei Ebenen unter der Wurzel -- ein Treffer hier beweist,
    dass `search()` tatsaechlich rekursiv ueber `list_children()` wandert, nicht
    nur die Wurzel selbst durchsucht."""
    base_url, _state = mock_webdav
    token = await _setup_nextcloud(client, db_session, test_settings, base_url)
    headers = _auth_header(token)

    res = await client.get("/api/v1/files/search?q=beach", headers=headers)
    assert res.status_code == 200, res.text
    hits = res.json()
    assert len(hits) == 1
    assert hits[0]["source_id"] == "nextcloud"
    assert hits[0]["entry"]["path"] == "/photos/vacation/beach.jpg"


@pytest.mark.asyncio
async def test_nextcloud_search_is_case_insensitive_and_matches_substrings(
    client, db_session, test_settings, mock_webdav
):
    base_url, _state = mock_webdav
    token = await _setup_nextcloud(client, db_session, test_settings, base_url)
    headers = _auth_header(token)

    res = await client.get("/api/v1/files/search?q=BEACH", headers=headers)
    assert res.status_code == 200, res.text
    assert {h["entry"]["name"] for h in res.json()} == {"beach.jpg"}

    # Teilstring, nicht nur exakter Name -- "not" matcht "notes.txt" UND "Nextcloud"
    # selbst kennt keinen Ordner "not", also nur die eine Datei.
    res2 = await client.get("/api/v1/files/search?q=not", headers=headers)
    assert res2.status_code == 200, res2.text
    assert {h["entry"]["name"] for h in res2.json()} == {"notes.txt"}


@pytest.mark.asyncio
async def test_nextcloud_search_finds_a_word_that_exists_only_in_file_content(
    client, db_session, test_settings, mock_webdav
):
    """search() las bisher
    NUR Dateinamen. "quetzalcoatl" steht ausschliesslich im Inhalt von
    journal.log -- ein Treffer beweist, dass jetzt tatsaechlich Inhalte
    gelesen werden."""
    base_url, _state = mock_webdav
    token = await _setup_nextcloud(client, db_session, test_settings, base_url)
    headers = _auth_header(token)

    res = await client.get("/api/v1/files/search?q=quetzalcoatl", headers=headers)
    assert res.status_code == 200, res.text
    hits = res.json()
    assert len(hits) == 1
    assert hits[0]["entry"]["path"] == "/photos/journal.log"


@pytest.mark.asyncio
@pytest.mark.parametrize("other_hit", [False, True])
async def test_nextcloud_search_marks_encoded_files_as_skipped(client, db_session, test_settings, mock_webdav, other_hit):
    base_url, state = mock_webdav
    token = await _setup_nextcloud(client, db_session, test_settings, base_url)
    state["fs"]["/photos/journal.log"]["gzip"] = True
    if other_hit:
        state["fs"]["/docs/notes.txt"]["content"] = b"quetzalcoatl"

    result = await client.get("/api/v1/files/search", params={"q": "quetzalcoatl"}, headers=_auth_header(token))
    assert result.status_code == 200, result.text
    assert result.headers.get("X-File-Search-Limited") == "1"
    assert [hit["entry"]["path"] for hit in result.json()] == (["/docs/notes.txt"] if other_hit else [])


@pytest.mark.asyncio
async def test_nextcloud_content_search_skips_binary_files(client, db_session, test_settings, mock_webdav):
    """receipt.pdf enthaelt "quetzalcoatl" ebenfalls im Inhalt -- muss trotzdem NICHT
    gefunden werden, weil `_looks_like_text()` application/pdf ausschliesst. Ohne
    diesen Test wuerde ein Bug, der jede Datei liest statt nur text-artige, beim
    vorigen Test unbemerkt bleiben (der findet die .log-Datei so oder so)."""
    base_url, _state = mock_webdav
    token = await _setup_nextcloud(client, db_session, test_settings, base_url)
    headers = _auth_header(token)

    res = await client.get("/api/v1/files/search?q=quetzalcoatl", headers=headers)
    assert res.status_code == 200, res.text
    paths = {h["entry"]["path"] for h in res.json()}
    assert "/photos/receipt.pdf" not in paths


@pytest.mark.asyncio
async def test_nextcloud_search_returns_empty_list_not_an_error_when_nothing_matches(
    client, db_session, test_settings, mock_webdav
):
    base_url, _state = mock_webdav
    token = await _setup_nextcloud(client, db_session, test_settings, base_url)
    headers = _auth_header(token)

    res = await client.get("/api/v1/files/search?q=xyz-nichts-passt-hier", headers=headers)
    assert res.status_code == 200, res.text
    assert res.json() == []
    assert "X-File-Search-Limited" not in res.headers


@pytest.mark.asyncio
@pytest.mark.parametrize(("large_folder", "expected"), [("/", []), ("/docs", ["/photos/vacation/beach.jpg"])])
async def test_nextcloud_reports_a_folder_over_the_listing_limit(
    client, db_session, test_settings, mock_webdav, monkeypatch, large_folder, expected,
):
    base_url, state = mock_webdav
    token = await _setup_nextcloud(client, db_session, test_settings, base_url)
    connector = sys.modules["nodvard_deck_ext_nextcloud.connector"]
    monkeypatch.setattr(connector, "_MAX_PROPFIND_BYTES", 2048)
    for i in range(10):
        state["fs"][f"{large_folder.rstrip('/')}/file-{i}.txt"] = {
            "is_dir": False, "content": b"", "mime": "text/plain",
        }
    headers = _auth_header(token)

    listing = await client.get("/api/v1/files/nextcloud/list", params={"path": large_folder}, headers=headers)
    search = await client.get("/api/v1/files/search", params={"q": "beach"}, headers=headers)
    assert listing.status_code == 502
    assert "zu groß" in listing.json()["detail"]
    assert search.status_code == 200
    assert search.headers["X-File-Search-Limited"] == "1"
    assert [hit["entry"]["path"] for hit in search.json()] == expected


def _write_self_signed_cert(tmp_path: Path) -> tuple[str, str]:
    """Ein ECHTES selbstsigniertes Zertifikat fuer `127.0.0.1` -- derselbe Ansatz wie
    `test_ext_proxmox.py::_write_self_signed_cert()`, hier fuer den WebDAV-Mock
    dupliziert statt importiert (dieselbe bewusste Unabhaengigkeit wie bei
    proxmox/backups: jede Extension bringt ihre eigene TLS-Verifikation mit)."""
    import datetime

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    now = datetime.datetime.now(datetime.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), critical=False
        )
        .sign(key, hashes.SHA256())
    )
    cert_path = tmp_path / "nextcloud-mock-selfsigned.crt"
    key_path = tmp_path / "nextcloud-mock-selfsigned.key"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
    )
    return str(cert_path), str(key_path)


@pytest_asyncio.fixture
async def mock_webdav_https(tmp_path: Path):
    """Wie `mock_webdav`, aber echtes TLS mit einem echten selbstsignierten
    Zertifikat -- siehe `_write_self_signed_cert()`."""
    app, state = _build_mock_webdav_app()
    cert_path, key_path = _write_self_signed_cert(tmp_path)

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()

    config = uvicorn.Config(
        app, host="127.0.0.1", port=port, log_level="warning", lifespan="off",
        ssl_certfile=cert_path, ssl_keyfile=key_path,
    )
    server = uvicorn.Server(config)
    serve_task = asyncio.ensure_future(server.serve())
    for _ in range(200):
        if server.started:
            break
        await asyncio.sleep(0.01)

    try:
        yield f"https://127.0.0.1:{port}", state
    finally:
        server.should_exit = True
        await serve_task


@pytest.mark.asyncio
async def test_nextcloud_https_self_signed_cert_fails_by_default(client, db_session, test_settings, mock_webdav_https):
    """Live gefunden gegen das echte cloud.home.example (Nginx Proxy Manager mit
    selbstsigniertem/lokalem Zertifikat): OHNE `tls_insecure_skip_verify` schlaegt
    JEDE Verbindung fehl -- derselbe Fehler wie bei proxmox/backups, hier fuer
    nextcloud bewiesen. Kein 500er, ein sauberes `healthy=False`."""
    base_url, _state = mock_webdav_https
    await _setup_nextcloud(client, db_session, test_settings, base_url)

    runtime = get_extension_runtime()
    loaded = runtime.loaded["nextcloud"]
    report = await loaded.instance.health(loaded.ctx)
    assert report.healthy is False


@pytest.mark.asyncio
async def test_nextcloud_https_self_signed_cert_succeeds_with_insecure_tls_setting(
    client, db_session, test_settings, mock_webdav_https
):
    """Mit `tls_insecure_skip_verify=true` gesetzt: derselbe echte TLS-Handshake
    gegen dasselbe echte selbstsignierte Zertifikat gelingt jetzt."""
    base_url, _state = mock_webdav_https
    await _setup_nextcloud(client, db_session, test_settings, base_url, extra_settings={"tls_insecure_skip_verify": True})

    runtime = get_extension_runtime()
    loaded = runtime.loaded["nextcloud"]
    report = await loaded.instance.health(loaded.ctx)
    assert report.healthy is True

@pytest.mark.asyncio
async def test_nextcloud_search_reaches_all_100000_names_and_more_than_500_folders(client, db_session, test_settings, mock_webdav):
    base_url, state = mock_webdav
    token = await _setup_nextcloud(client, db_session, test_settings, base_url)
    state["fs"] = {"/": {"is_dir": True}}
    for i in range(600):
        state["fs"][f"/ordner{i:03d}"] = {"is_dir": True}
    for i in range(100_000):
        state["fs"][f"/ordner{i % 600:03d}/treffer{i:06d}.bin"] = {"is_dir": False, "content": b"", "mime": "application/octet-stream"}
    headers = _auth_header(token)
    state["calls"].clear()
    cursor = 0
    for _ in range(2):
        assert cursor is not None
        response = await client.get("/api/v1/files/search/page", params={"q": "treffer", "sources": "nextcloud", "cursor": cursor}, headers=headers)
        assert response.status_code == 200, response.text
        page = response.json()
        assert page["total"] == 100_000 and len(page["items"]) == 500
        cursor = page["next_cursor"]
        assert page["failed_sources"] == []
    assert sum(method == "PROPFIND" for method, *_ in state["calls"]) == 601

@pytest.mark.asyncio
async def test_nextcloud_content_search_reaches_files_after_the_first_50(client, db_session, test_settings, mock_webdav):
    base_url, state = mock_webdav
    token = await _setup_nextcloud(client, db_session, test_settings, base_url)
    state["fs"] = {"/": {"is_dir": True}}
    for i in range(60):
        state["fs"][f"/datei{i:03d}.txt"] = {"is_dir": False, "content": b"gesucht" if i == 59 else b"anderer Inhalt", "mime": "text/plain"}
    response = await client.get("/api/v1/files/search/page?q=gesucht", headers=_auth_header(token))
    assert response.status_code == 200, response.text
    assert [hit["entry"]["path"] for hit in response.json()["items"]] == ["/datei059.txt"]


@pytest.mark.asyncio
@pytest.mark.parametrize("unreadable", ["/", "/photos"])
async def test_nextcloud_search_reports_unreadable_folders(client, db_session, test_settings, mock_webdav, unreadable):
    base_url, state = mock_webdav
    token = await _setup_nextcloud(client, db_session, test_settings, base_url)
    state["unreadable"] = {unreadable}
    response = await client.get("/api/v1/files/search/page?q=notes", headers=_auth_header(token))
    assert response.status_code == 200
    page = response.json()
    assert page["failed_sources"] == ["nextcloud"]
    assert [hit["entry"]["path"] for hit in page["items"]] == ([] if unreadable == "/" else ["/docs/notes.txt"])


@pytest.mark.asyncio
async def test_nextcloud_search_checks_each_folder_once(client, db_session, test_settings, mock_webdav):
    base_url, state = mock_webdav
    token = await _setup_nextcloud(client, db_session, test_settings, base_url)
    state["extra_children"] = {"/docs": ["/photos"], "/photos": ["/docs"]}
    state["calls"].clear()
    response = await asyncio.wait_for(client.get("/api/v1/files/search/page?q=notes", headers=_auth_header(token)), timeout=5)
    assert response.status_code == 200 and response.json()["failed_sources"] == []
    assert [hit["entry"]["path"] for hit in response.json()["items"]] == ["/docs/notes.txt"]
    assert sorted(path for method, path, *_ in state["calls"] if method == "PROPFIND") == ["/", "/docs", "/photos", "/photos/vacation"]


@pytest.mark.asyncio
async def test_nextcloud_search_reports_when_the_content_budget_runs_out(
    client, db_session, test_settings, mock_webdav, monkeypatch, webdav_modules,
):
    capabilities, _, _ = webdav_modules
    base_url, state = mock_webdav
    token = await _setup_nextcloud(client, db_session, test_settings, base_url)
    state["fs"]["/docs/notes.txt"]["content"] = b"beach"
    monkeypatch.setattr(capabilities, "_MAX_CONTENT_READS", 0)
    response = await client.get("/api/v1/files/search/page?q=beach", headers=_auth_header(token))
    assert response.status_code == 200
    page = response.json()
    assert page["failed_sources"] == ["nextcloud"]
    assert [hit["entry"]["path"] for hit in page["items"]] == ["/photos/vacation/beach.jpg"]
