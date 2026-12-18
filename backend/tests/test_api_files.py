"""Kern-Dateimanager -- `api/v1/files.py` (docs/04-API.md Paragraph 3).
Gegen eine FAKE `FileSource`/`FileSourceProvider`
getestet (kein SSH/WebDAV noetig) -- die echten Quellen sind in
`test_ext_terminal.py`/`test_ext_nextcloud.py` gegen echte Server bewiesen; hier geht
es um den generischen Fan-out/Fehler-Uebersetzung/Transfer-Code selbst, der ALLEN
Quellen gemeinsam ist.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import PurePosixPath

import pytest
from httpx import AsyncClient, RemoteProtocolError
from nodvard_sdk import FileEntry, FileSourceCaps, Page, SourceInfo
from nodvard_sdk.capabilities import FileSourceProvider

from nodvard_deck.ext.runtime import get_extension_runtime, reset_extension_runtime


class _FakeFileSource:
    def __init__(self, source_id: str = "fake", *, caps: FileSourceCaps | None = None) -> None:
        self.source_id = source_id
        self.label = "Fake-Quelle"
        self.icon = "file"
        self.caps = caps or FileSourceCaps(write=True, rename=True, remove=True, mkdir=True, search=True, range_read=True)
        self.files: dict[str, bytes] = {"/notes.txt": b"hallo welt"}
        self.calls: list[tuple] = []

    async def stat(self, path: PurePosixPath) -> FileEntry:
        p = str(path)
        if p not in self.files:
            raise FileNotFoundError(p)
        return FileEntry(name=path.name, path=p, is_dir=False, size=len(self.files[p]), modified_at=datetime.now(timezone.utc), mime="text/plain")

    async def list_dir(self, path: PurePosixPath, *, cursor: str | None = None) -> Page[FileEntry]:
        items = [
            FileEntry(name=PurePosixPath(p).name, path=p, is_dir=False, size=len(c), modified_at=None, mime="text/plain")
            for p, c in self.files.items()
        ]
        return Page(items=items)

    async def open_read(self, path: PurePosixPath, *, offset: int = 0):
        content = self.files[str(path)]
        yield content[offset:]

    async def open_write(self, path: PurePosixPath, stream, *, size: int | None = None) -> FileEntry:
        chunks = [chunk async for chunk in stream]
        data = b"".join(chunks)
        self.files[str(path)] = data
        self.calls.append(("write", str(path), data))
        return FileEntry(name=path.name, path=str(path), is_dir=False, size=len(data), modified_at=None, mime=None)

    async def mkdir(self, path: PurePosixPath) -> FileEntry:
        self.calls.append(("mkdir", str(path)))
        return FileEntry(name=path.name, path=str(path), is_dir=True, size=None, modified_at=None, mime=None)

    async def remove(self, path: PurePosixPath, *, recursive: bool = False) -> None:
        self.files.pop(str(path), None)
        self.calls.append(("remove", str(path), recursive))

    async def rename(self, src: PurePosixPath, dst: PurePosixPath) -> FileEntry:
        self.files[str(dst)] = self.files.pop(str(src))
        self.calls.append(("rename", str(src), str(dst)))
        return FileEntry(name=dst.name, path=str(dst), is_dir=False, size=len(self.files[str(dst)]), modified_at=None, mime=None)

    async def search(self, query: str, *, root: PurePosixPath):
        for p, c in self.files.items():
            if query in p:
                yield FileEntry(name=PurePosixPath(p).name, path=p, is_dir=False, size=len(c), modified_at=None, mime=None)

    async def info(self) -> SourceInfo:
        return SourceInfo(healthy=True)


class _BrokenFileSource(_FakeFileSource):
    async def stat(self, path: PurePosixPath) -> FileEntry:
        raise ConnectionError("Server nicht erreichbar")


class _FakeProvider:
    def __init__(self, sources: list) -> None:
        self._sources = sources

    async def file_sources(self) -> list:
        return self._sources


def _register(*sources) -> None:
    get_extension_runtime().capabilities.provide("fake-ext", FileSourceProvider, _FakeProvider(list(sources)))


@pytest.fixture(autouse=True)
def _reset_runtime():
    reset_extension_runtime()
    yield
    reset_extension_runtime()


async def _bootstrap_owner(client, username="owner1", password="correct-horse-battery"):
    await client.post("/api/v1/auth/bootstrap", json={"username": username, "password": password, "setup_code": "TEST-CODE-2345"})
    login = await client.post("/api/v1/auth/login", json={"username": username, "password": password})
    assert login.status_code == 200, login.text
    return login.json()["access_token"]


def _auth_header(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.asyncio
async def test_list_sources_aggregates_across_providers(client, db_session):
    _register(_FakeFileSource("a"), _FakeFileSource("b"))
    token = await _bootstrap_owner(client)

    res = await client.get("/api/v1/files/sources", headers=_auth_header(token))
    assert res.status_code == 200, res.text
    assert {s["source_id"] for s in res.json()} == {"a", "b"}


@pytest.mark.asyncio
async def test_a_source_names_its_server_only_when_it_has_one(client, db_session):
    """`host_id` ist optional (SDK): eine SSH-Quelle nennt ihren Server, damit der Dateimanager Status und
    Betriebssystem zeigen kann; Quellen ohne Server (oder mit einem unbrauchbaren Wert) liefern None."""
    server, plain, broken = _FakeFileSource("ssh"), _FakeFileSource("cloud"), _FakeFileSource("kaputt")
    server.host_id = "h-pi"
    broken.host_id = 42
    _register(server, plain, broken)
    token = await _bootstrap_owner(client)

    res = await client.get("/api/v1/files/sources", headers=_auth_header(token))
    assert res.status_code == 200, res.text
    assert {s["source_id"]: s["host_id"] for s in res.json()} == {"ssh": "h-pi", "cloud": None, "kaputt": None}


@pytest.mark.asyncio
async def test_list_stat_download_roundtrip(client, db_session):
    _register(_FakeFileSource("fake"))
    token = await _bootstrap_owner(client)
    headers = _auth_header(token)

    listing = await client.get("/api/v1/files/fake/list?path=/", headers=headers)
    assert listing.status_code == 200
    assert {i["name"] for i in listing.json()["items"]} == {"notes.txt"}

    stat = await client.get("/api/v1/files/fake/stat?path=/notes.txt", headers=headers)
    assert stat.status_code == 200
    assert stat.json()["size"] == len(b"hallo welt")

    download = await client.get("/api/v1/files/fake/download?path=/notes.txt", headers=headers)
    assert download.status_code == 200
    assert download.content == b"hallo welt"


@pytest.mark.parametrize("mime", ["text/html", "image/svg+xml", "application/pdf"])
async def test_download_sandboxes_active_content(client, monkeypatch, mime):
    source = _FakeFileSource()
    name = "bericht\"\r\nX-Test: injected.html"
    path = "/" + name
    source.files[path] = b"<script>document.cookie</script>"

    async def stat(p):
        return FileEntry(name=name, path=str(p), is_dir=False, size=len(source.files[path]), mime=mime)

    monkeypatch.setattr(source, "stat", stat)
    _register(source)
    token = await _bootstrap_owner(client)
    response = await client.get("/api/v1/files/fake/download", params={"path": path}, headers=_auth_header(token))
    assert response.status_code == 200
    assert response.content == source.files[path]
    assert response.headers["content-disposition"].startswith("attachment; filename*=UTF-8''")
    assert "%0D%0A" in response.headers["content-disposition"]
    assert "x-test" not in response.headers
    assert "sandbox" in response.headers["content-security-policy"]
    assert "default-src 'none'" in response.headers["content-security-policy"]
    assert response.headers["x-content-type-options"] == "nosniff"


@pytest.mark.asyncio
async def test_download_honors_range_header_when_source_supports_it(client, db_session):
    source = _FakeFileSource("fake")
    _register(source)
    token = await _bootstrap_owner(client)

    res = await client.get(
        "/api/v1/files/fake/download?path=/notes.txt", headers={**_auth_header(token), "Range": "bytes=6-"}
    )
    assert res.status_code == 206, res.text
    assert res.content == b"welt"
    assert res.headers["content-range"] == "bytes 6-9/10"


class _ReadableSourceError(Exception):
    """Wie `WebDavError`/`SshError`: der Text ist schon ein fertiger deutscher Satz."""

    readable = True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("range_header", "offset", "end"),
    [("bytes=0-0", 0, 0), ("bytes=2-6", 2, 6), ("bytes=-3", 7, 9),
     ("bytes=-100", 0, 9), ("bytes=4-", 4, 9), ("bytes=2-100", 2, 9)],
)
async def test_download_limits_range_and_closes_source(client, range_header, offset, end):
    class Source(_FakeFileSource):
        closed = False
        read_chunks = 0

        async def open_read(self, path, *, offset=0):
            self.calls.append(("read", offset))
            content = self.files[str(path)]
            try:
                for start in range(offset, len(content), 3):
                    self.read_chunks += 1
                    yield content[start:start + 3]
            finally:
                self.closed = True

    source = Source()
    _register(source)
    token = await _bootstrap_owner(client)
    response = await client.get(
        "/api/v1/files/fake/download?path=/notes.txt",
        headers={**_auth_header(token), "Range": range_header},
    )
    assert response.status_code == 206, response.text
    assert response.content == source.files["/notes.txt"][offset:end + 1]
    assert response.headers["content-range"] == f"bytes {offset}-{end}/10"
    assert "content-length" not in response.headers
    assert source.calls == [("read", offset)]
    assert source.read_chunks == (end - offset + 3) // 3
    assert source.closed


@pytest.mark.asyncio
@pytest.mark.parametrize("range_header", ["bytes=10-", "bytes=4-2", "bytes=-0"])
@pytest.mark.parametrize("content", [b"hallo welt", b""])
async def test_download_rejects_unsatisfiable_range(client, range_header, content):
    source = _FakeFileSource()
    source.files["/notes.txt"] = content
    _register(source)
    token = await _bootstrap_owner(client)
    response = await client.get(
        "/api/v1/files/fake/download?path=/notes.txt",
        headers={**_auth_header(token), "Range": range_header},
    )
    assert response.status_code == 416
    assert response.headers["content-range"] == f"bytes */{len(content)}"


@pytest.mark.asyncio
@pytest.mark.parametrize("range_header", ["items=0-1", "bytes=0-1,4-5", "bytes=-", "bytes=abc"])
async def test_download_ignores_unsupported_range(client, range_header):
    source = _FakeFileSource()
    _register(source)
    token = await _bootstrap_owner(client)
    response = await client.get(
        "/api/v1/files/fake/download?path=/notes.txt",
        headers={**_auth_header(token), "Range": range_header},
    )
    assert response.status_code == 200
    assert response.content == source.files["/notes.txt"]
    assert "content-range" not in response.headers


class _StreamSource(_FakeFileSource):
    """Quelle mit frei waehlbarem Lesestrom: `chunks` werden geliefert, oder `error` kommt gleich beim ersten
    Abruf (bevor etwas geliefert wird). `closed` zeigt, ob der Strom am Ende geschlossen wurde."""

    def __init__(self, source_id: str = "fake", *, chunks=(), error: BaseException | None = None) -> None:
        super().__init__(source_id)
        self.files["/leer.txt"] = b""
        self.chunks = list(chunks)
        self.error = error
        self.closed = False

    async def open_read(self, path: PurePosixPath, *, offset: int = 0):
        try:
            if self.error is not None:
                raise self.error
            for chunk in self.chunks:
                yield chunk
        finally:
            self.closed = True


@pytest.mark.asyncio
async def test_download_rejects_range_when_source_is_empty(client):
    source = _StreamSource()
    _register(source)
    token = await _bootstrap_owner(client)
    response = await client.get(
        "/api/v1/files/fake/download?path=/notes.txt",
        headers={**_auth_header(token), "Range": "bytes=2-6"},
    )

    assert response.status_code == 502, response.text
    assert "Dateibereich nicht vollständig geliefert" in response.json()["detail"]
    assert "content-range" not in response.headers
    assert source.closed


@pytest.mark.asyncio
@pytest.mark.parametrize("chunks", [[b""], [b"l"], [b"", b"l", b"lo"]])
async def test_download_aborts_range_when_source_ends_early(running_app, chunks):
    http_base, _ = running_app
    source = _StreamSource(chunks=chunks)
    _register(source)

    async with AsyncClient(base_url=http_base, timeout=5) as client:
        token = await _bootstrap_owner(client)
        async with client.stream(
            "GET",
            "/api/v1/files/fake/download?path=/notes.txt",
            headers={**_auth_header(token), "Range": "bytes=2-6"},
        ) as response:
            assert response.status_code == 206
            assert response.headers["content-range"] == "bytes 2-6/10"
            assert "content-length" not in response.headers
            with pytest.raises(RemoteProtocolError):
                await response.aread()

    assert source.closed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "expected_status", "expected_text"),
    [
        (ConnectionError("Server nicht erreichbar"), 502, "Zugriff auf die Quelle fehlgeschlagen"),
        (_ReadableSourceError("Die Quelle hat umgeleitet (HTTP 302)."), 502, "Die Quelle hat umgeleitet (HTTP 302)."),
        (FileNotFoundError("weg"), 404, "'/notes.txt' nicht gefunden."),
    ],
)
@pytest.mark.parametrize("range_header", [None, "bytes=2-"])
async def test_download_reports_a_failure_at_the_start_as_an_error(
    client, db_session, error, expected_status, expected_text, range_header
):
    """Starlette schickt den Antwortkopf (200/206) schon beim Start des Stroms. Scheitert die Quelle gleich beim
    ersten Teil (Nextcloud antwortet mit einer Weiterleitung oder 404), kam beim Browser ein 200 mit leerem oder
    abgebrochenem Koerper an. Jetzt kommt der Fehler der Quelle als HTTP-Fehler, auch bei einer Bereichsanfrage."""
    source = _StreamSource(error=error)
    _register(source)
    headers = _auth_header(await _bootstrap_owner(client))
    if range_header:
        headers["Range"] = range_header

    res = await client.get("/api/v1/files/fake/download?path=/notes.txt", headers=headers)

    assert res.status_code == expected_status, res.text
    assert expected_text in res.json()["detail"]
    assert source.closed is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("chunks", "expected"),
    [
        ([b"hallo ", b"welt"], b"hallo welt"),
        ([b"", b"hallo welt"], b"hallo welt"),  # ein leerer erster Teil ist keine leere Datei
        ([b"hallo welt"], b"hallo welt"),
        ([], b""),  # leere Datei: 200 ohne Inhalt
    ],
)
async def test_download_streams_every_chunk_and_closes_the_source(client, db_session, chunks, expected):
    source = _StreamSource(chunks=chunks)
    _register(source)
    headers = _auth_header(await _bootstrap_owner(client))
    path = "/leer.txt" if not chunks else "/notes.txt"

    res = await client.get(f"/api/v1/files/fake/download?path={path}", headers=headers)

    assert res.status_code == 200, res.text
    assert res.content == expected
    assert res.headers["accept-ranges"] == "bytes"
    assert source.closed is True


async def _no_audit(*_args, **_kwargs) -> None:
    """Ersetzt das Protokoll in Tests, die den Endpunkt ohne Datenbank aufrufen."""


@pytest.mark.asyncio
async def test_download_closes_the_source_even_if_the_body_is_never_read(monkeypatch):
    """Der erste Teil ist beim Aufbau der Antwort schon geholt; wird der Koerper nie gelesen (Browser weg, bevor
    der Strom beginnt), schliesst die Nacharbeit der Antwort den Strom, statt ihn bis zur Muellabfuhr offen zu lassen."""
    import types

    from nodvard_deck.api.v1 import files as files_api
    from nodvard_deck.api.v1.files import download_file

    monkeypatch.setattr(files_api, "_audit", _no_audit)
    source = _StreamSource(chunks=[b"hallo ", b"welt"])
    _register(source)

    response = await download_file(
        "fake", "/notes.txt", types.SimpleNamespace(headers={}), types.SimpleNamespace(id="u-1", is_owner=True), None
    )

    assert source.closed is False  # der Strom steht nach dem ersten Teil
    await response.background()
    assert source.closed is True


@pytest.mark.asyncio
async def test_download_closes_the_source_if_the_audit_entry_fails(monkeypatch):
    """Scheitert der Protokoll-Eintrag nach dem ersten Teil, gibt es keine Antwort und damit keine Nacharbeit, die den
    Strom schliesst. Der Endpunkt schliesst ihn dann selbst."""
    import types

    from nodvard_deck.api.v1 import files as files_api

    async def broken_audit(*_args, **_kwargs):
        raise RuntimeError("Protokoll nicht beschreibbar")

    monkeypatch.setattr(files_api, "_audit", broken_audit)
    source = _StreamSource(chunks=[b"hallo ", b"welt"])
    _register(source)

    with pytest.raises(RuntimeError, match="Protokoll nicht beschreibbar"):
        await files_api.download_file(
            "fake", "/notes.txt", types.SimpleNamespace(headers={}), types.SimpleNamespace(id="u-1", is_owner=True), None
        )

    assert source.closed is True


@pytest.mark.asyncio
async def test_download_closes_the_source_if_the_body_is_abandoned_midway(monkeypatch):
    """Bricht die Antwort mitten im Strom ab (der Generator wird geschlossen), wird auch der Strom der Quelle geschlossen."""
    import types

    from nodvard_deck.api.v1 import files as files_api
    from nodvard_deck.api.v1.files import download_file

    monkeypatch.setattr(files_api, "_audit", _no_audit)
    source = _StreamSource(chunks=[b"hallo ", b"welt"])
    _register(source)
    response = await download_file(
        "fake", "/notes.txt", types.SimpleNamespace(headers={}), types.SimpleNamespace(id="u-1", is_owner=True), None
    )

    body = response.body_iterator
    assert await anext(body) == b"hallo "
    await body.aclose()

    assert source.closed is True


@pytest.mark.asyncio
async def test_unknown_source_returns_404(client, db_session):
    _register(_FakeFileSource("fake"))
    token = await _bootstrap_owner(client)

    res = await client.get("/api/v1/files/does-not-exist/list?path=/", headers=_auth_header(token))
    assert res.status_code == 404


@pytest.mark.asyncio
async def test_source_info_returns_the_sources_health(client, db_session):
    """`FileSource.info()` war
    Vertragspflicht, aber nie ueber die API erreichbar -- Quota/Health-Panel
    blieb totes Gepaeck."""
    _register(_FakeFileSource("fake"))
    token = await _bootstrap_owner(client)

    res = await client.get("/api/v1/files/fake/info", headers=_auth_header(token))
    assert res.status_code == 200, res.text
    assert res.json()["healthy"] is True


@pytest.mark.asyncio
async def test_source_info_for_a_broken_source_reports_unhealthy_not_a_502(client, db_session):
    """Anders als stat()/list_dir(): eine kaputte Quelle soll HIER als sichtbares
    `healthy=False` zurueckkommen (das Info-Panel IST der Fehlerindikator), nicht
    als generischer 502 -- deshalb eine eigene FileSource, deren info() selbst
    einen SourceInfo mit healthy=False liefert, statt zu werfen."""

    class _UnhealthySource(_FakeFileSource):
        async def info(self) -> SourceInfo:
            return SourceInfo(healthy=False, message="Verbindung abgelehnt")

    _register(_UnhealthySource("flaky"))
    token = await _bootstrap_owner(client)

    res = await client.get("/api/v1/files/flaky/info", headers=_auth_header(token))
    assert res.status_code == 200, res.text
    assert res.json()["healthy"] is False
    assert res.json()["message"] == "Verbindung abgelehnt"


@pytest.mark.asyncio
async def test_source_info_for_unknown_source_returns_404(client, db_session):
    token = await _bootstrap_owner(client)
    res = await client.get("/api/v1/files/does-not-exist/info", headers=_auth_header(token))
    assert res.status_code == 404


@pytest.mark.asyncio
async def test_source_exception_is_translated_to_a_clean_502(client, db_session):
    """`_call()` normalisiert JEDEN Fehler einer Quelle -- eine rohe
    `ConnectionError` (wie sie SFTP/WebDAV realistisch werfen koennten) darf nie als
    500 mit Stacktrace beim Client ankommen."""
    import re

    _register(_BrokenFileSource("broken"))
    token = await _bootstrap_owner(client)

    res = await client.get("/api/v1/files/broken/stat?path=/notes.txt", headers=_auth_header(token))
    assert res.status_code == 502
    assert re.fullmatch(
        r"Zugriff auf die Quelle fehlgeschlagen: Die Verbindung zum Server ist abgebrochen\. "
        r"Fehlerkennung: [0-9a-f]{32}\.",
        res.json()["detail"],
    )
    assert "Server nicht erreichbar" not in res.text


@pytest.mark.asyncio
async def test_upload_mkdir_rename_remove_roundtrip(client, db_session):
    source = _FakeFileSource("fake")
    _register(source)
    token = await _bootstrap_owner(client)
    headers = _auth_header(token)

    uploaded = await client.post("/api/v1/files/fake/upload?path=/new.txt", headers=headers, content=b"neu")
    assert uploaded.status_code == 200, uploaded.text
    assert source.files["/new.txt"] == b"neu"

    made = await client.post("/api/v1/files/fake/mkdir", json={"path": "/sub"}, headers=headers)
    assert made.status_code == 200, made.text
    assert ("mkdir", "/sub") in source.calls

    renamed = await client.post("/api/v1/files/fake/rename", json={"src": "/new.txt", "dst": "/renamed.txt"}, headers=headers)
    assert renamed.status_code == 200, renamed.text
    assert "/renamed.txt" in source.files

    removed = await client.post("/api/v1/files/fake/remove", json={"path": "/renamed.txt"}, headers=headers)
    assert removed.status_code == 200, removed.text
    assert "/renamed.txt" not in source.files


@pytest.mark.asyncio
async def test_write_op_rejected_when_source_lacks_the_capability(client, db_session):
    read_only = _FakeFileSource("ro", caps=FileSourceCaps(write=False))
    _register(read_only)
    token = await _bootstrap_owner(client)

    res = await client.post("/api/v1/files/ro/upload?path=/x.txt", headers=_auth_header(token), content=b"x")
    assert res.status_code == 409


@pytest.mark.asyncio
async def test_search_fans_out_and_skips_sources_without_search_cap(client, db_session):
    searchable = _FakeFileSource("a")
    searchable.files = {"/report.txt": b"x", "/other.txt": b"y"}
    not_searchable = _FakeFileSource("b", caps=FileSourceCaps(search=False))
    not_searchable.files = {"/report.txt": b"z"}
    _register(searchable, not_searchable)
    token = await _bootstrap_owner(client)

    res = await client.get("/api/v1/files/search?q=report", headers=_auth_header(token))
    assert res.status_code == 200, res.text
    hits = res.json()
    assert {h["source_id"] for h in hits} == {"a"}
    assert hits[0]["entry"]["path"] == "/report.txt"


@pytest.mark.asyncio
async def test_transfer_streams_between_two_distinct_sources_and_creates_a_job_run(client, db_session):
    import asyncio

    src = _FakeFileSource("src")
    dst = _FakeFileSource("dst")
    dst.files = {}
    _register(src, dst)
    token = await _bootstrap_owner(client)

    res = await client.post(
        "/api/v1/files/transfer",
        json={"from": {"source": "src", "path": "/notes.txt"}, "to": {"source": "dst", "path": "/copy.txt"}},
        headers=_auth_header(token),
    )
    assert res.status_code == 200, res.text
    run_id = res.json()["run_id"]

    for _ in range(100):
        if "/copy.txt" in dst.files:
            break
        await asyncio.sleep(0.02)
    assert dst.files["/copy.txt"] == b"hallo welt"

    from nodvard_deck.models import JobRun

    run = await db_session.get(JobRun, run_id)
    for _ in range(100):
        await db_session.refresh(run)
        if run.status != "running":
            break
        await asyncio.sleep(0.02)
    assert run.status == "succeeded"
    assert run.job_id is None
    assert run.actor["id"] is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("error_type", [ConnectionError, RuntimeError])
async def test_transfer_marks_run_as_failed_when_the_target_write_raises(client, db_session, caplog, error_type):
    import asyncio
    import re

    class _BrokenWriteSource(_FakeFileSource):
        async def open_write(self, path, stream, *, size=None):
            raise error_type("vertraulich-transfer /srv/private/target")

    src = _FakeFileSource("src")
    dst = _BrokenWriteSource("dst")
    _register(src, dst)
    token = await _bootstrap_owner(client)

    res = await client.post(
        "/api/v1/files/transfer",
        json={"from": {"source": "src", "path": "/notes.txt"}, "to": {"source": "dst", "path": "/copy.txt"}},
        headers=_auth_header(token),
    )
    assert res.status_code == 200, res.text
    run_id = res.json()["run_id"]

    from nodvard_deck.models import JobRun

    run = await db_session.get(JobRun, run_id)
    for _ in range(100):
        await db_session.refresh(run)
        if run.status != "running":
            break
        await asyncio.sleep(0.02)
    assert run.status == "failed"
    assert re.search(r"Fehlerkennung: [0-9a-f]{32}\.", run.error or "")
    assert "vertraulich-transfer" not in (run.error or "") + caplog.text
    assert all(record.exc_info is None for record in caplog.records)


@pytest.mark.asyncio
@pytest.mark.parametrize("protected_source", ["src", "dst"])
async def test_transfer_error_requires_execute_and_both_source_permissions(client, db_session, protected_source):
    import asyncio
    from types import SimpleNamespace

    from nodvard_deck.core.security import hash_password
    from nodvard_deck.core.ws_hub import get_ws_hub
    from nodvard_deck.models import Role, RolePermission, User

    fail_transfer = asyncio.Event()
    reason = "Dateiübertragung in der Testquelle fehlgeschlagen."

    class _TransferError(Exception):
        readable = True

    class _FailingTarget(_FakeFileSource):
        async def open_write(self, path, stream, *, size=None):
            await fail_transfer.wait()
            raise _TransferError(reason)

    src, dst = _FakeFileSource("src"), _FailingTarget("dst")
    src.required_permission = "files.nextcloud" if protected_source == "src" else "files.read"
    dst.required_permission = "files.nextcloud" if protected_source == "dst" else "files.read"
    _register(src, dst)
    token = await _bootstrap_owner(client)
    permissions = {
        "viewer": ["files.read", "jobs.read", "files.nextcloud"],
        "executor": ["files.read", "jobs.read", "hosts.execute"],
        "reader": ["files.read", "jobs.read", "hosts.execute", "files.nextcloud"],
    }
    accounts = {}
    password = "test-files-role-password"
    for name, rights in permissions.items():
        db_session.add(User(
            username=name, password_hash=hash_password(password),
            roles=[Role(name=f"transfer-{name}", permissions=[RolePermission(permission=right) for right in rights])],
        ))
    await db_session.commit()
    for name in permissions:
        login = await client.post("/api/v1/auth/login", json={"username": name, "password": password})
        assert login.status_code == 200
        accounts[name] = _auth_header(login.json()["access_token"])

    res = await client.post(
        "/api/v1/files/transfer",
        json={"from": {"source": "src", "path": "/notes.txt"}, "to": {"source": "dst", "path": "/copy.txt"}},
        headers=_auth_header(token),
    )
    assert res.status_code == 200, res.text
    run_id = res.json()["run_id"]
    channel = f"runs.{run_id}"

    hub = get_ws_hub()
    messages = {name: asyncio.Queue() for name in permissions}
    for name, rights in permissions.items():
        connection = hub.connect(SimpleNamespace(send_json=messages[name].put), user_id=name, permissions=rights)
        hub.subscribe(connection, channel)
    fail_transfer.set()

    for name, inbox in messages.items():
        can_read = name == "reader"
        error = reason if can_read else None
        event = await asyncio.wait_for(inbox.get(), timeout=5)
        expected_payload = {"status": "failed", "error": error}
        if not can_read:
            expected_payload["output_hidden"] = True
        assert event == {"type": "event", "channel": channel, "payload": expected_payload}, name

        detail = await client.get(f"/api/v1/runs/{run_id}", headers=accounts[name])
        assert detail.status_code == 200, detail.text
        assert detail.json()["status"] == "failed"
        assert detail.json()["error"] == error, name
        assert detail.json()["output_hidden"] is not can_read, name

        output = await client.get(f"/api/v1/runs/{run_id}/output", headers=accounts[name])
        assert output.status_code == 200, output.text
        assert output.headers["X-Output-Hidden"] == ("false" if can_read else "true"), name


@pytest.mark.asyncio
async def test_files_endpoints_require_authentication(client, db_session):
    _register(_FakeFileSource("fake"))
    unauthenticated = await client.get("/api/v1/files/sources")
    assert unauthenticated.status_code == 401


@pytest.mark.asyncio
async def test_upload_larger_than_the_general_request_limit_is_accepted(client, db_session):
    """Dateien-Upload hat eine eigene, hoehere Grenze als normale Anfragen (1 MiB)."""
    source = _FakeFileSource("fake")
    _register(source)
    token = await _bootstrap_owner(client)

    data = b"d" * (3 * 1024 * 1024)
    uploaded = await client.post("/api/v1/files/fake/upload?path=/gross.bin", headers=_auth_header(token), content=data)
    assert uploaded.status_code == 200, uploaded.text
    assert source.files["/gross.bin"] == data


class _TruncatingFileSource(_FakeFileSource):
    """Eine Quelle, die direkt ins Ziel schreibt: `open_write` leert eine vorhandene Datei sofort ("wb"), noch
    bevor der Koerper gelesen wird."""

    def __init__(self, source_id: str = "fake") -> None:
        super().__init__(source_id)
        self.open_write_calls = 0

    async def open_write(self, path: PurePosixPath, stream, *, size: int | None = None) -> FileEntry:
        self.open_write_calls += 1
        self.files[str(path)] = b""
        return await super().open_write(path, stream, size=size)


@pytest.mark.asyncio
async def test_upload_over_the_configured_limit_is_refused_before_the_target_is_opened(client, db_session, monkeypatch):
    from nodvard_deck.config import get_settings

    monkeypatch.setattr(get_settings(), "files_max_upload_bytes", 2 * 1024 * 1024)
    source = _TruncatingFileSource("fake")
    source.files["/wichtig.bin"] = b"altes Wissen"
    _register(source)
    token = await _bootstrap_owner(client)

    too_big = await client.post(
        "/api/v1/files/fake/upload?path=/wichtig.bin", headers=_auth_header(token), content=b"d" * (3 * 1024 * 1024)
    )
    assert too_big.status_code == 413
    assert "2 MB" in too_big.json()["detail"], too_big.text
    assert too_big.headers.get("connection") == "close", "sonst liest uvicorn den ungelesenen Rest des Koerpers noch ganz ein"
    assert source.open_write_calls == 0, "die Quelle darf das Ziel gar nicht erst oeffnen (eine direkt schreibende kuerzt es dabei auf 0 Byte)"
    assert source.files["/wichtig.bin"] == b"altes Wissen"

    fits = await client.post(
        "/api/v1/files/fake/upload?path=/passt.bin", headers=_auth_header(token), content=b"d" * (2 * 1024 * 1024)
    )
    assert fits.status_code == 200, fits.text
    assert source.open_write_calls == 1 and source.files["/passt.bin"] == b"d" * (2 * 1024 * 1024)


@pytest.mark.asyncio
async def test_upload_below_the_general_request_limit_but_over_a_smaller_file_limit_is_refused_too(client, db_session, monkeypatch):
    from nodvard_deck.config import get_settings

    # Eine Grenze unter der allgemeinen (1 MiB) greift die Middleware allein nicht; der Handler prueft die Laenge selbst.
    monkeypatch.setattr(get_settings(), "files_max_upload_bytes", 100 * 1024)
    source = _TruncatingFileSource("fake")
    source.files["/wichtig.bin"] = b"altes Wissen"
    _register(source)
    token = await _bootstrap_owner(client)

    too_big = await client.post(
        "/api/v1/files/fake/upload?path=/wichtig.bin", headers=_auth_header(token), content=b"d" * (200 * 1024)
    )
    assert too_big.status_code == 413 and "100 KB" in too_big.json()["detail"], too_big.text
    assert source.open_write_calls == 0 and source.files["/wichtig.bin"] == b"altes Wissen"


class _SmallDiskSource(_TruncatingFileSource):
    """Meldet über `free_bytes` wenig freien Platz (oder scheitert dabei mit `broken`)."""

    def __init__(self, free: int | None = 1000, *, broken: bool = False) -> None:
        super().__init__("fake")
        self.free = free
        self.broken = broken
        self.asked: list[str] = []

    async def free_bytes(self, path: PurePosixPath) -> int | None:
        self.asked.append(str(path))
        if self.broken:
            raise OSError("statvfs nicht unterstützt")
        return self.free


@pytest.mark.asyncio
async def test_upload_bigger_than_the_free_space_of_the_target_is_refused_before_it_is_opened(client, db_session):
    source = _SmallDiskSource(free=1000)
    source.files["/wichtig.bin"] = b"altes Wissen"
    _register(source)
    token = await _bootstrap_owner(client)

    too_big = await client.post("/api/v1/files/fake/upload?path=/wichtig.bin", headers=_auth_header(token), content=b"d" * 2000)
    assert too_big.status_code == 507, too_big.text
    assert "nicht genug Platz" in too_big.json()["detail"] and too_big.headers.get("connection") == "close"
    assert source.open_write_calls == 0 and source.files["/wichtig.bin"] == b"altes Wissen"
    assert source.asked == ["/wichtig.bin"]

    fits = await client.post("/api/v1/files/fake/upload?path=/klein.bin", headers=_auth_header(token), content=b"d" * 500)
    assert fits.status_code == 200, fits.text
    assert source.files["/klein.bin"] == b"d" * 500


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["unbekannt", "kaputt"])
async def test_upload_goes_through_when_the_target_does_not_know_its_free_space(client, db_session, kind):
    source = _SmallDiskSource(free=None, broken=kind == "kaputt")
    _register(source)
    token = await _bootstrap_owner(client)

    uploaded = await client.post("/api/v1/files/fake/upload?path=/gross.bin", headers=_auth_header(token), content=b"d" * 5000)
    assert uploaded.status_code == 200, uploaded.text
    assert source.open_write_calls == 1


@pytest.mark.asyncio
async def test_upload_below_the_default_limit_still_reaches_the_source(client, db_session):
    source = _TruncatingFileSource("fake")
    _register(source)
    token = await _bootstrap_owner(client)

    uploaded = await client.post("/api/v1/files/fake/upload?path=/gross.bin", headers=_auth_header(token), content=b"d" * (3 * 1024 * 1024))
    assert uploaded.status_code == 200, uploaded.text
    assert source.open_write_calls == 1

@pytest.mark.asyncio
async def test_unpaged_source_lists_100000_files_in_pages(client, db_session):
    class Counted(_FakeFileSource):
        scans = 0

        async def list_dir(self, path, *, cursor=None):
            page = await super().list_dir(path, cursor=cursor)
            self.scans += 1
            return page

    source = Counted()
    source.files = {f"/datei{i:06d}": b"x" for i in reversed(range(100_000))}
    _register(source)
    headers = _auth_header(await _bootstrap_owner(client))
    seen = []
    cursor = None
    while True:
        params = {"path": "/", "paged": "true"}
        if cursor is not None:
            params["cursor"] = cursor
        response = await client.get("/api/v1/files/fake/list", params=params, headers=headers)
        assert response.status_code == 200, response.text
        page = response.json()
        assert page["total"] == 100_000 and len(page["items"]) <= 500
        seen.extend(entry["path"] for entry in page["items"])
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert seen == [f"/datei{i:06d}" for i in range(100_000)]
    assert source.scans == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("entry_limit", [100, 8])
async def test_page_cache_keeps_other_users_cursors(monkeypatch, entry_limit):
    from nodvard_deck.api.v1 import files

    monkeypatch.setattr(files, "_PAGE_SIZE", 2)
    monkeypatch.setattr(files, "_MAX_CACHED_PAGE_ENTRIES", entry_limit, raising=False)
    cache = files._PageCache[int]()
    first_scope = ("anna", "/")
    _, first = cache.start(first_scope, [0, 1, 2, 3], [])
    for i in range(8):
        other_scope = ("ben", f"/{i}")
        _, other = cache.start(other_scope, [4, 5, 6, 7], [])
        assert cache.resume(other_scope, int(other))[0] == [6, 7]
    _, third = cache.start(("carla", "/"), [8, 9, 10, 11], [])
    assert cache.resume(("carla", "/"), int(third))[0] == [10, 11]
    assert cache.resume(first_scope, int(first))[0] == [2, 3]
    assert not cache.snapshots


@pytest.mark.asyncio
async def test_page_cache_reserves_entry_space_for_another_account(monkeypatch):
    from nodvard_deck.api.v1 import files

    monkeypatch.setattr(files, "_PAGE_SIZE", 2)
    monkeypatch.setattr(files, "_MAX_CACHED_PAGE_ENTRIES", 8, raising=False)
    monkeypatch.setattr(files, "_MAX_USER_PAGE_ENTRIES", 4, raising=False)
    cache = files._PageCache[int]()
    for folder in ("/eins", "/zwei"):
        cache.start(("anna", folder), [0, 1, 2, 3], [])
    _, cursor = cache.start(("ben", "/"), [4, 5, 6, 7], [])
    assert cache.resume(("ben", "/"), int(cursor))[0] == [6, 7]
    assert sum(len(snapshot.items) for snapshot in cache.snapshots.values()) == 4


@pytest.mark.asyncio
async def test_list_keeps_old_clients_and_the_order_of_an_open_list(client, db_session):
    class Native(_FakeFileSource):
        async def list_dir(self, path, *, cursor=None):
            assert cursor == "deck:550"
            return Page(items=[FileEntry(name="native", path="/native", is_dir=False)])

    source = _FakeFileSource()
    source.files = {f"/datei{i:04d}": b"x" for i in range(502)}
    _register(source, Native("native"))
    headers = _auth_header(await _bootstrap_owner(client))
    legacy = await client.get("/api/v1/files/fake/list", headers=headers)
    assert len(legacy.json()["items"]) == 502 and legacy.json()["next_cursor"] is None
    native = await client.get("/api/v1/files/native/list", params={"cursor": "deck:550"}, headers=headers)
    assert [entry["path"] for entry in native.json()["items"]] == ["/native"]
    first = await client.get("/api/v1/files/fake/list", params={"paged": "true"}, headers=headers)
    assert len(first.json()["items"]) == 500
    del source.files["/datei0000"]
    second = await client.get("/api/v1/files/fake/list", params={"paged": "true", "cursor": first.json()["next_cursor"]}, headers=headers)
    assert [entry["path"] for entry in second.json()["items"]] == ["/datei0500", "/datei0501"]
    wrong_folder = await client.get("/api/v1/files/fake/list", params={
        "path": "/anderer", "paged": "true", "cursor": first.json()["next_cursor"],
    }, headers=headers)
    assert wrong_folder.status_code == 400


@pytest.mark.asyncio
async def test_search_pages_keep_results_when_another_source_recovers(client, db_session):
    class Intermittent(_FakeFileSource):
        broken = True

        async def search(self, query, *, root):
            if self.broken:
                raise ConnectionError
            yield FileEntry(name="datei", path="/datei", is_dir=False)

    broken = Intermittent("anfang")
    source = _FakeFileSource("ende")
    source.files = {f"/datei{i:04d}": b"x" for i in range(502)}
    _register(broken, source)
    headers = _auth_header(await _bootstrap_owner(client))
    first = (await client.get("/api/v1/files/search/page?q=datei", headers=headers)).json()
    assert first["failed_sources"] == ["anfang"]
    broken.broken = False
    params = {"q": "datei", "cursor": first["next_cursor"]}
    second = (await client.get("/api/v1/files/search/page", params=params, headers=headers)).json()
    assert second["failed_sources"] == ["anfang"]
    assert [hit["entry"]["path"] for hit in second["items"]] == ["/datei0500", "/datei0501"]
    assert second["next_cursor"] is None
    retry = await client.get("/api/v1/files/search/page", params=params, headers=headers)
    assert retry.status_code == 200
    assert retry.json() == second


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["search", "search/page"])
async def test_search_reaches_later_sources_while_earlier_ones_wait(client, db_session, monkeypatch, route):
    from nodvard_deck.api.v1 import files
    from nodvard_sdk.errors import FileSearchIncomplete

    release = asyncio.Event()

    class HeldSource(_FakeFileSource):
        async def search(self, query, *, root):
            await release.wait()
            yield FileEntry(name="treffer", path="/treffer", is_dir=False)

    class LaterSource(_FakeFileSource):
        async def search(self, query, *, root):
            release.set()
            yield FileEntry(name="treffer", path="/treffer", is_dir=False)

    class PartialSource(_FakeFileSource):
        async def search(self, query, *, root):
            yield FileEntry(name="treffer", path="/treffer", is_dir=False)
            raise FileSearchIncomplete

    monkeypatch.setattr(files, "_SEARCH_TIMEOUT_S", 0.1)
    monkeypatch.setattr(files, "_SOURCE_SEARCH_TIMEOUT_S", 0.1)
    _register(HeldSource("a"), HeldSource("b"), LaterSource("c"), PartialSource("d"))
    headers = _auth_header(await _bootstrap_owner(client))
    response = await client.get(f"/api/v1/files/{route}?q=treffer", headers=headers)
    assert response.status_code == 200
    body = response.json()
    assert [hit["source_id"] for hit in (body if isinstance(body, list) else body["items"])] == ["a", "b", "c", "d"]
    if route == "search":
        assert response.headers["X-File-Search-Incomplete"] == "true"
    else:
        assert body["failed_sources"] == ["d"]


@pytest.mark.asyncio
async def test_search_accepts_async_iterators_and_closes_on_early_stop(client, db_session, monkeypatch):
    from nodvard_deck.api.v1 import files

    class Entries:
        def __init__(self, count):
            self.count = count
            self.read = 0

        def __aiter__(self):
            return self

        async def __anext__(self):
            if self.read == self.count:
                raise StopAsyncIteration
            self.read += 1
            return FileEntry(name=str(self.read), path=f"/{self.read}", is_dir=False)

    class Closable(Entries):
        closed = False

        async def aclose(self):
            self.closed = True

    complete, overflowing = Entries(1), Closable(20)

    class IteratorSource(_FakeFileSource):
        def search(self, query, *, root):
            return complete if self.source_id == "a" else overflowing

    monkeypatch.setattr(files, "_MAX_SEARCH_HITS", 5, raising=False)
    _register(IteratorSource("a"), IteratorSource("b"))
    headers = _auth_header(await _bootstrap_owner(client))
    response = await client.get("/api/v1/files/search/page?q=datei", headers=headers)
    assert response.status_code == 200
    page = response.json()
    assert len(page["items"]) == 5 and page["failed_sources"] == ["b"]
    assert overflowing.closed and overflowing.read == 5


@pytest.mark.asyncio
async def test_legacy_search_limits_results_and_concurrent_searches(client, db_session, monkeypatch):
    from nodvard_deck.api.v1 import files

    started, release = asyncio.Event(), asyncio.Event()

    class HeldSource(_FakeFileSource):
        async def search(self, query, *, root):
            started.set()
            await release.wait()
            for i in range(201):
                yield FileEntry(name=str(i), path=f"/{i}", is_dir=False)

    monkeypatch.setattr(files, "_search_slots", asyncio.Semaphore(1))
    _register(HeldSource())
    headers = _auth_header(await _bootstrap_owner(client))
    first = asyncio.create_task(client.get("/api/v1/files/search?q=datei", headers=headers))
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        busy = await asyncio.wait_for(client.get("/api/v1/files/search/page?q=datei", headers=headers), timeout=5)
        assert busy.status_code == 429
    finally:
        release.set()
        response = await first
    assert response.status_code == 200 and len(response.json()) == 200


@pytest.mark.asyncio
async def test_search_pages_count_all_hits_and_filter_sources(client, db_session):
    source = _FakeFileSource()
    source.files = {f"/datei{i:06d}": b"x" for i in range(100_000)}
    blocked = _FakeFileSource("gesperrt")
    blocked.files = {"/datei-andere-quelle": b"x"}
    _register(source, blocked)
    headers = _auth_header(await _bootstrap_owner(client))
    cursor = 0
    for offset in range(0, 100_000, 500):
        response = await client.get("/api/v1/files/search/page", params={"q": "datei", "sources": "fake", "cursor": cursor}, headers=headers)
        assert response.status_code == 200, response.text
        page = response.json()
        assert page["total"] == 100_000 and page["failed_sources"] == []
        assert [hit["entry"]["path"] for hit in page["items"]] == [f"/datei{i:06d}" for i in range(offset, offset + 500)]
        cursor = page["next_cursor"]
        assert (cursor is None) == (offset == 99_500)
    assert (await client.get("/api/v1/files/search/page", params={"q": "datei", "cursor": -1}, headers=headers)).status_code == 422


@pytest.mark.asyncio
async def test_search_page_reports_failed_sources_and_closes_streams(client, db_session):
    closed = []

    class Broken(_FakeFileSource):
        async def search(self, query, *, root):
            try:
                yield FileEntry(name="eins", path="/eins", is_dir=False)
                raise ConnectionError("Verbindung weg")
            finally:
                closed.append(self.source_id)

    _register(Broken("kaputt"), _FakeFileSource("lesbar"))
    headers = _auth_header(await _bootstrap_owner(client))
    response = await client.get("/api/v1/files/search/page?q=notes", headers=headers)
    page = response.json()
    assert response.status_code == 200 and page["failed_sources"] == ["kaputt"]
    assert {hit["source_id"] for hit in page["items"]} == {"kaputt", "lesbar"}
    assert closed == ["kaputt"]
