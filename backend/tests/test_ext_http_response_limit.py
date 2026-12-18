import gzip
import zlib

import httpx
import pytest
from nodvard_deck.ext import context
from nodvard_deck.ext.context import HttpHandle, _PermissionChecker


class ResponseStream(httpx.AsyncByteStream):
    def __init__(self, chunks):
        self.chunks = chunks
        self.read = 0
        self.closed = False

    async def __aiter__(self):
        for chunk in self.chunks:
            self.read += 1
            yield chunk

    async def aclose(self):
        self.closed = True


@pytest.mark.parametrize("method, options", [
    ("get", {}), ("post", {}), ("request", {}),
    ("get", {"insecure_tls": True}),
    ("get", {"pinned_sha256": "ab" * 32}),
    ("request", {"use_cookie_jar": False}),
    ("request", {"max_response_bytes": 64}),
])
@pytest.mark.parametrize("encoding", [None, "gzip"])
@pytest.mark.parametrize("length", [None, "1"])
async def test_http_response_limit_stops_reading(monkeypatch, method, options, encoding, length):
    limit = options.get("max_response_bytes", 64)
    monkeypatch.setattr(context, "HTTP_MAX_RESPONSE_BYTES", 2 * limit if "max_response_bytes" in options else limit)
    chunks = [b"a" * limit, b"b", b"c" * limit]
    if encoding:
        compressor = zlib.compressobj(wbits=31)
        chunks = [compressor.compress(chunk) + compressor.flush(zlib.Z_SYNC_FLUSH) for chunk in chunks]
        decompressobj = zlib.decompressobj
        decoder_limits = []

        class ObservedDecoder:
            def __init__(self, *args, **kwargs):
                self.decoder = decompressobj(*args, **kwargs)

            def decompress(self, data, max_length=0):
                decoder_limits.append(max_length)
                return self.decoder.decompress(data, max_length)

            def __getattr__(self, name):
                return getattr(self.decoder, name)

        monkeypatch.setattr(zlib, "decompressobj", ObservedDecoder)
    stream = ResponseStream(chunks)
    headers = {}
    if encoding:
        headers["content-encoding"] = encoding
    if length:
        headers["content-length"] = length

    def respond(request):
        return httpx.Response(200, headers=headers, stream=stream)

    monkeypatch.setattr(context, "_direct_transport", lambda *args, **kwargs: httpx.MockTransport(respond))
    permissions = ["net.outbound", "net.outbound.insecure_tls"]
    handle = HttpHandle(_PermissionChecker("test-ext", permissions), permissions)
    try:
        with pytest.raises(httpx.HTTPError, match="zu groß"):
            if method == "request":
                await handle.request("GET", "https://example.com/status", **options)
            else:
                await getattr(handle, method)("https://example.com/status", **options)
        assert stream.read == 2
        assert stream.closed
        if encoding:
            # Ein zusätzliches Byte reicht, um eine Überschreitung zu erkennen.
            assert decoder_limits == [limit + 1, 1]
    finally:
        await handle.aclose()


@pytest.mark.parametrize("encoding, wbits, split", [
    (None, None, 5), ("gzip", 31, 5),
    ("deflate", 15, 5), ("deflate", -15, 5),
    ("deflate", 15, 1), ("deflate", -15, 1),
])
@pytest.mark.parametrize("status", [200, 400])
async def test_http_response_at_limit_remains_readable(monkeypatch, encoding, wbits, split, status):
    body = b'{"status":"ok"}' + b" " * 64
    monkeypatch.setattr(context, "HTTP_MAX_RESPONSE_BYTES", len(body), raising=False)
    wire_body = zlib.compress(body, wbits=wbits) if encoding else body
    stream = ResponseStream([wire_body[:split], wire_body[split:]])
    headers = {"content-type": "application/json", "set-cookie": "session=test; Path=/"}
    if encoding:
        headers["content-encoding"] = encoding
    monkeypatch.setattr(context, "_direct_transport", lambda *args, **kwargs: httpx.MockTransport(
        lambda request: httpx.Response(status, headers=headers, stream=stream),
    ))
    handle = HttpHandle(_PermissionChecker("test-ext", ["net.outbound"]), ["net.outbound"])
    try:
        response = await handle.get("https://example.com/status", params={"detail": "1"})
        assert response.status_code == status
        assert response.content == body
        assert response.text == body.decode()
        assert response.json() == {"status": "ok"}
        assert await response.aread() == body
        assert response.request.url.params["detail"] == "1"
        assert response.cookies["session"] == "test"
        assert handle._client.cookies["session"] == "test"
        assert response.is_closed and stream.closed
    finally:
        await handle.aclose()


@pytest.mark.parametrize("split", [None, 1, 16])
@pytest.mark.parametrize("last_byte", [b"\x07", b"\x00"])
async def test_http_response_accepts_raw_deflate_with_a_zlib_prefix(monkeypatch, split, last_byte):
    # Der gespeicherte Raw-Deflate-Block beginnt mit einem gültigen zlib-Header.
    body = b"\x01\x80" + b"a" * 32766 + last_byte
    stored_block = b"\x78" + len(body).to_bytes(2, "little") + (0xFFFF - len(body)).to_bytes(2, "little")
    wire_body = stored_block + body + zlib.compress(b"", wbits=-15)
    stream = ResponseStream([wire_body[:split], wire_body[split:]] if split else [wire_body])
    monkeypatch.setattr(context, "_direct_transport", lambda *args, **kwargs: httpx.MockTransport(
        lambda request: httpx.Response(200, headers={"content-encoding": "deflate"}, stream=stream),
    ))
    permissions = ["net.outbound"]
    handle = HttpHandle(_PermissionChecker("test-ext", permissions), permissions)
    try:
        response = await handle.request("GET", "https://example.com/status", max_response_bytes=len(wire_body))
        assert response.content == body
        assert stream.closed
    finally:
        await handle.aclose()


@pytest.mark.parametrize(("wbits", "missing_bytes"), [(15, 4), (-15, 1)])
async def test_http_response_checks_deflate_end(monkeypatch, wbits, missing_bytes):
    wire_body = zlib.compress(b'{"status":"ok"}', wbits=wbits)
    stream = ResponseStream([wire_body[:-missing_bytes]])
    monkeypatch.setattr(context, "_direct_transport", lambda *args, **kwargs: httpx.MockTransport(
        lambda request: httpx.Response(200, headers={"content-encoding": "deflate"}, stream=stream),
    ))
    permissions = ["net.outbound"]
    handle = HttpHandle(_PermissionChecker("test-ext", permissions), permissions)
    try:
        with pytest.raises(httpx.DecodingError, match="Unvollständig"):
            await handle.get("https://example.com/status")
        assert stream.closed
    finally:
        await handle.aclose()


@pytest.mark.parametrize("over_limit", [False, True])
async def test_http_response_counts_received_bytes(monkeypatch, over_limit):
    body = b"ok"
    wire_body = gzip.compress(body)
    monkeypatch.setattr(context, "HTTP_MAX_RESPONSE_BYTES", len(wire_body) - over_limit)
    stream = ResponseStream([wire_body[:10], wire_body[10:]])
    monkeypatch.setattr(context, "_direct_transport", lambda *args, **kwargs: httpx.MockTransport(
        lambda request: httpx.Response(200, stream=stream, headers={"content-encoding": "gzip"}),
    ))
    permissions = ["net.outbound"]
    handle = HttpHandle(_PermissionChecker("test-ext", permissions), permissions)
    try:
        if over_limit:
            with pytest.raises(httpx.ProtocolError, match="zu groß"):
                await handle.get("https://example.com/status")
        else:
            response = await handle.get("https://example.com/status")
            assert response.content == body
        assert stream.read == 2
        assert stream.closed
    finally:
        await handle.aclose()


@pytest.mark.parametrize("split", [False, True])
@pytest.mark.parametrize("over_limit", [False, True])
async def test_http_response_shares_limit_across_gzip_members(monkeypatch, split, over_limit):
    first, second = b"a" * 48, b"b" * 48
    monkeypatch.setattr(context, "HTTP_MAX_RESPONSE_BYTES", 64 if over_limit else len(first + second))
    members = [gzip.compress(first), gzip.compress(second)]
    stream = ResponseStream(members if split else [b"".join(members)])
    monkeypatch.setattr(context, "_direct_transport", lambda *args, **kwargs: httpx.MockTransport(
        lambda request: httpx.Response(200, stream=stream, headers={"content-encoding": "gzip"}),
    ))
    permissions = ["net.outbound"]
    handle = HttpHandle(_PermissionChecker("test-ext", permissions), permissions)
    try:
        if over_limit:
            with pytest.raises(httpx.ProtocolError, match="zu groß"):
                await handle.get("https://example.com/status")
        else:
            response = await handle.get("https://example.com/status")
            assert response.content == first + second
        assert stream.closed
    finally:
        await handle.aclose()


@pytest.mark.parametrize("split", [False, True])
@pytest.mark.parametrize("count", [2, 3])
async def test_http_response_limits_gzip_members(monkeypatch, split, count):
    monkeypatch.setattr(context, "_HTTP_MAX_GZIP_MEMBERS", 2, raising=False)
    parts = [b"eins", b"zwei", b"drei"][:count]
    members = [gzip.compress(part) for part in parts]
    stream = ResponseStream(members if split else [b"".join(members)])
    monkeypatch.setattr(context, "_direct_transport", lambda *args, **kwargs: httpx.MockTransport(
        lambda request: httpx.Response(200, stream=stream, headers={"content-encoding": "gzip"}),
    ))
    permissions = ["net.outbound"]
    handle = HttpHandle(_PermissionChecker("test-ext", permissions), permissions)
    try:
        if count == 3:
            with pytest.raises(httpx.DecodingError, match="zu viele gzip-Abschnitte"):
                await handle.get("https://example.com/status")
        else:
            response = await handle.get("https://example.com/status")
            assert response.content == b"".join(parts)
        assert stream.closed
    finally:
        await handle.aclose()


@pytest.mark.parametrize("method, status", [("GET", 200), ("HEAD", 200), ("GET", 204), ("GET", 304)])
async def test_http_response_checks_gzip_trailer(monkeypatch, method, status):
    truncated = method == "GET" and status == 200
    if truncated:
        wire_body = gzip.compress(b'{"status":"ok"}')[:-1]
        stream = ResponseStream([wire_body])
    else:
        stream = ResponseStream([])
    monkeypatch.setattr(context, "_direct_transport", lambda *args, **kwargs: httpx.MockTransport(
        lambda request: httpx.Response(status, stream=stream, headers={"content-encoding": "gzip"}),
    ))
    permissions = ["net.outbound"]
    handle = HttpHandle(_PermissionChecker("test-ext", permissions), permissions)
    try:
        if truncated:
            with pytest.raises(httpx.DecodingError, match="Unvollständiger gzip-Abschnitt"):
                await handle.request(method, "https://example.com/status")
        else:
            response = await handle.request(method, "https://example.com/status")
            assert response.content == b""
        assert stream.closed
    finally:
        await handle.aclose()


@pytest.mark.parametrize("method, status", [("HEAD", 200), ("HEAD", 404), ("GET", 204), ("GET", 304)])
async def test_http_response_without_body_preserves_encoding_header(monkeypatch, method, status):
    stream = ResponseStream([])

    def respond(request):
        assert request.headers["accept-encoding"] == "br"
        return httpx.Response(status, headers={"content-encoding": "br", "etag": '"test"'}, stream=stream)

    monkeypatch.setattr(context, "_direct_transport", lambda *args, **kwargs: httpx.MockTransport(respond))
    permissions = ["net.outbound"]
    handle = HttpHandle(_PermissionChecker("test-ext", permissions), permissions)
    try:
        response = await handle.request(method, "https://example.com/status", headers={"accept-encoding": "br"})
        assert response.status_code == status
        assert response.headers["content-encoding"] == "br"
        assert response.headers["etag"] == '"test"'
        assert response.content == await response.aread() == b""
        assert stream.closed
    finally:
        await handle.aclose()


async def test_http_response_decodes_stacked_encodings_in_small_chunks(monkeypatch):
    body = b'{"status":"ok"}' + b" " * 48
    gzip_body = zlib.compress(body, level=0, wbits=31)
    chunk_size = 16
    monkeypatch.setattr(context, "HTTP_MAX_RESPONSE_BYTES", 128)
    monkeypatch.setattr(context, "_HTTP_DECODE_CHUNK_BYTES", chunk_size, raising=False)
    stream = ResponseStream([zlib.compress(gzip_body)])
    decode_chunk = context._BoundedHttpDecoder._decode_chunk
    deflate_output_sizes = []

    def bounded_decode_chunk(decoder, data):
        assert len(data) <= chunk_size
        decoded = decode_chunk(decoder, data)
        if decoder._encoding == "deflate":
            deflate_output_sizes.append(len(decoded))
        return decoded

    monkeypatch.setattr(context._BoundedHttpDecoder, "_decode_chunk", bounded_decode_chunk)

    def respond(request):
        return httpx.Response(200, stream=stream, headers=[("content-encoding", "gzip"), ("content-encoding", "deflate")])

    monkeypatch.setattr(context, "_direct_transport", lambda *args, **kwargs: httpx.MockTransport(respond))
    permissions = ["net.outbound"]
    handle = HttpHandle(_PermissionChecker("test-ext", permissions), permissions)
    try:
        response = await handle.get("https://example.com/status")
        assert response.content == body
        assert max(deflate_output_sizes) > chunk_size
        assert stream.closed
    finally:
        await handle.aclose()


async def test_http_response_limit_applies_before_digest_retry(monkeypatch):
    monkeypatch.setattr(context, "HTTP_MAX_RESPONSE_BYTES", 64)
    stream = ResponseStream([gzip.compress(b"Anmeldung erforderlich " * 8), b""])
    calls = []

    def respond(request):
        calls.append(request)
        return httpx.Response(401, stream=stream, headers={
            "content-encoding": "gzip",
            "www-authenticate": 'Digest realm="test", nonce="test", qop="auth"',
        })

    monkeypatch.setattr(context, "_direct_transport", lambda *args, **kwargs: httpx.MockTransport(respond))
    permissions = ["net.outbound"]
    handle = HttpHandle(_PermissionChecker("test-ext", permissions), permissions)
    try:
        with pytest.raises(httpx.ProtocolError, match="zu groß"):
            await handle.get("https://example.com/status", auth=httpx.DigestAuth("user", "test"))
        assert len(calls) == 1
        assert stream.read == 1
        assert stream.closed
    finally:
        await handle.aclose()


@pytest.mark.parametrize("encoding", ["br", "zstd", "gzip, gzip, gzip, gzip, gzip"])
async def test_http_response_rejects_unsupported_encoding_before_reading(monkeypatch, encoding):
    stream = ResponseStream([b"Antwort"])

    def respond(request):
        assert request.headers["accept-encoding"] == "gzip, deflate"
        return httpx.Response(200, stream=stream, headers={"content-encoding": encoding})

    monkeypatch.setattr(context, "_direct_transport", lambda *args, **kwargs: httpx.MockTransport(respond))
    permissions = ["net.outbound"]
    handle = HttpHandle(_PermissionChecker("test-ext", permissions), permissions)
    try:
        with pytest.raises(httpx.DecodingError, match="nicht unterstützte Kodierung"):
            await handle.get("https://example.com/status")
        assert stream.read == 0
        assert stream.closed
    finally:
        await handle.aclose()
