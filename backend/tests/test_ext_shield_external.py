"""Außenprüfung: Portvergleich, Dienstzuordnung und Zertifikatsbefunde."""

from __future__ import annotations

import asyncio
import json
import math
import ssl
import sys
import warnings
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

EXT_DIR = Path(__file__).resolve().parents[2] / "extensions" / "shield"


@pytest.fixture
def external(monkeypatch):
    monkeypatch.syspath_prepend(str(EXT_DIR / "src"))
    from nodvard_deck_ext_shield import external

    yield external
    for name in list(sys.modules):
        if name.startswith("nodvard_deck_ext_shield"):
            del sys.modules[name]


def _host(**kwargs):
    values = dict(id="h1", address="192.0.2.10", name="server", credential_port=2222, metadata={})
    return SimpleNamespace(**(values | kwargs))


def _ctx(host=None, services=()):
    provider = SimpleNamespace(list_services=AsyncMock(return_value=list(services)))
    return SimpleNamespace(
        hosts=SimpleNamespace(get=AsyncMock(return_value=host or _host())),
        capabilities=SimpleNamespace(query=AsyncMock(return_value=[provider])),
        exec=SimpleNamespace(run=AsyncMock(side_effect=AssertionError("Keine Befehle auf dem Server"))),
    )


def _certificate(hostname="app.example.test", days=30, with_key=False):
    key = ec.generate_private_key(ec.SECP256R1())
    issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, hostname)])
    certificate = (
        x509.CertificateBuilder().subject_name(issuer).issuer_name(issuer).public_key(key.public_key())
        .serial_number(x509.random_serial_number()).not_valid_before(datetime.now(UTC) - timedelta(days=1))
        .not_valid_after(datetime.now(UTC) + timedelta(days=days))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(hostname)]), critical=False)
        .sign(key, hashes.SHA256())
    )
    der = certificate.public_bytes(serialization.Encoding.DER)
    return (der, key) if with_key else der


@pytest.mark.asyncio
async def test_first_success_is_baseline_and_next_run_reports_new_port(external, monkeypatch):
    ctx = _ctx()
    opened = {22}

    async def scan(_address, ports, **_kwargs):
        return {port: "open" if port in opened else "closed" for port in ports}, False

    monkeypatch.setattr(external, "_scan_ports", scan)
    first = await external.check_host(ctx, "h1")
    assert first["status"] == "ok"
    assert first["ports_complete"] is False
    assert first["open_ports"] == [22]
    assert first["new_ports"] == []
    opened.add(443)
    second = await external.check_host(ctx, "h1", first)
    assert second["status"] == "warning"
    assert second["new_ports"] == [443]
    assert isinstance(second["checked_at"], float)
    ctx.exec.run.assert_not_called()


@pytest.mark.asyncio
async def test_unknown_ports_cannot_replace_successful_baseline(external, monkeypatch):
    previous = {"status": "ok", "open_ports": [22, 443]}
    monkeypatch.setattr(external, "_scan_ports", AsyncMock(return_value=({22: "open", 443: "unknown"}, False)))
    result = await external.check_host(_ctx(), "h1", previous)
    assert result["status"] == "unavailable"
    assert result["ports_complete"] is False
    assert result["error"]
    assert result["new_ports"] == []
    assert previous == {"status": "ok", "open_ports": [22, 443]}


@pytest.mark.asyncio
async def test_filtered_ports_on_reachable_host_allow_reachability_comparison(external, monkeypatch):
    scan = AsyncMock(return_value=({22: "open", 443: "filtered", 80: "filtered"}, False))
    monkeypatch.setattr(external, "_scan_ports", scan)
    first = await external.check_host(_ctx(), "h1")
    assert first["status"] == "warning"
    assert first["ports_complete"] is False
    scan.return_value = ({22: "open", 443: "open", 80: "filtered"}, False)
    second = await external.check_host(_ctx(), "h1", first)
    assert second["new_ports"] == [443]
    scan.return_value = ({22: "filtered", 443: "filtered", 80: "filtered"}, False)
    failed = await external.check_host(_ctx(), "h1", second)
    assert failed["status"] == "unavailable"
    assert failed["ports_complete"] is False
    assert failed["error"]


@pytest.mark.asyncio
async def test_failed_previous_run_is_not_used_for_comparison(external, monkeypatch):
    monkeypatch.setattr(external, "_scan_ports", AsyncMock(return_value=({443: "open"}, False)))
    result = await external.check_host(_ctx(), "h1", {"status": "unavailable", "open_ports": []})
    assert result["new_ports"] == []


@pytest.mark.asyncio
async def test_first_seen_service_port_and_changed_address_are_not_newly_open(external, monkeypatch):
    monkeypatch.setattr(external, "_scan_ports", AsyncMock(return_value=({12345: "open"}, False)))
    ctx = _ctx(services=[{"host_id": "h1", "published_ports": [12345]}])
    previous = {"status": "ok", "open_ports": [], "checked_ports": [22, 443], "address": "192.0.2.10"}
    result = await external.check_host(ctx, "h1", previous)
    assert result["new_ports"] == []
    previous.update(checked_ports=[12345], address="192.0.2.11")
    assert (await external.check_host(ctx, "h1", previous))["new_ports"] == []


@pytest.mark.asyncio
async def test_service_targets_keep_custom_hostname_and_ignore_other_hosts(external, monkeypatch):
    host = _host(metadata={"services": [{"url": "https://metadata.example.test:9443/path?token=secret"}]})
    ctx = _ctx(host, [
        {"host_id": "h1", "published_ports": [10443, 12345], "url": "https://app.example.test:10443/"},
        {"host_id": "h2", "host_address": host.address, "published_ports": [45678], "url": "https://other.example.test"},
        {"host_address": host.address, "published_ports": [12346], "url": "https://192.0.2.10:12346"},
    ])
    scan = AsyncMock(return_value=({22: "open"}, False))
    certificate = AsyncMock(return_value={"status": "ok"})
    monkeypatch.setattr(external, "_scan_ports", scan)
    monkeypatch.setattr(external, "_certificate", certificate)
    result = await external.check_host(ctx, "h1")
    assert result["status"] == "ok"
    address, ports = scan.call_args.args
    assert address == host.address
    assert {2222, 10443, 12345, 12346} <= set(ports)
    assert len(ports) <= 128
    targets = {(call.args[0], call.args[1]) for call in certificate.call_args_list}
    assert targets == {("app.example.test", 10443), ("metadata.example.test", 9443), ("192.0.2.10", 12346)}


@pytest.mark.asyncio
async def test_catalog_failure_is_not_a_clean_empty_service_list(external, monkeypatch):
    ctx = _ctx()
    ctx.capabilities.query.side_effect = RuntimeError("offline")
    monkeypatch.setattr(external, "_scan_ports", AsyncMock(return_value=({22: "open"}, False)))
    result = await external.check_host(ctx, "h1")
    assert result["status"] == "unavailable"
    assert any("Dienstkatalog" in warning for warning in result["warnings"])


@pytest.mark.asyncio
async def test_invalid_known_service_url_is_not_a_clean_result(external, monkeypatch):
    ctx = _ctx(services=[{"host_id": "h1", "url": "https://example.test:invalid/"}])
    monkeypatch.setattr(external, "_scan_ports", AsyncMock(return_value=({22: "open"}, False)))
    result = await external.check_host(ctx, "h1")
    assert result["status"] == "unavailable"
    assert any("Dienstadresse" in warning for warning in result["warnings"])


@pytest.mark.asyncio
async def test_missing_host_and_dns_failure_are_unavailable(external, monkeypatch):
    ctx = _ctx()
    ctx.hosts.get.return_value = None
    assert (await external.check_host(ctx, "missing"))["status"] == "unavailable"
    monkeypatch.setattr(external, "_scan_ports", AsyncMock(side_effect=OSError("DNS")))
    result = await external.check_host(_ctx(), "h1")
    assert result["status"] == "unavailable"
    assert result["error"]


@pytest.mark.asyncio
async def test_default_scan_is_incomplete_when_a_known_open_port_is_omitted(external, monkeypatch):
    open_port = 60000
    known_ports = [*range(20000, 20200), open_port]
    ctx = _ctx(services=[{"host_id": "h1", "published_ports": known_ports}])
    connect = AsyncMock(side_effect=lambda _address, port: "open" if port == open_port else "closed")
    monkeypatch.setattr(external, "_connect", connect)

    result = await external.check_host(ctx, "h1")

    assert len(connect.await_args_list) == external.MAX_PORTS
    assert open_port not in [call.args[1] for call in connect.await_args_list]
    assert result["open_ports"] == []
    assert result["status"] == "unavailable"
    assert result["ports_complete"] is False


@pytest.mark.asyncio
async def test_scan_includes_all_tcp_ports_without_service_limit(external, monkeypatch):
    ctx = _ctx(services=[{"host_id": "h1", "published_ports": list(range(20000, 20200))}])
    scan = AsyncMock(return_value=({22: "open"}, False))
    monkeypatch.setattr(external, "_scan_ports", scan)
    result = await external.check_host(ctx, "h1", scan_all_ports=True)
    assert set(scan.call_args.args[1]) == set(range(1, 65536))
    assert len(scan.call_args.args[1]) == 65535
    assert result["status"] == "ok"


@pytest.mark.asyncio
async def test_expiry_hostname_and_self_signed_are_separate_findings(external, monkeypatch):
    handshake = AsyncMock(side_effect=[ssl.SSLCertVerificationError("self signed"), (_certificate(days=10), "TLSv1.3")])
    monkeypatch.setattr(external, "_handshake", handshake)
    monkeypatch.setattr(external, "_weak_protocols", AsyncMock(return_value=(["TLS 1.0"], True)))
    result = await external._certificate("wrong.example.test", 443, datetime.now(UTC).timestamp())
    assert result["status"] == "warning"
    assert result["self_signed"] is True
    assert result["hostname_matches"] is False
    assert result["trusted"] is False
    assert result["days_remaining"] == 9
    assert result["expires_at"] > datetime.now(UTC).timestamp()
    assert result["weak_protocols"] == ["TLS 1.0"]
    assert any("14 Tagen" in warning for warning in result["warnings"])
    assert any("Heimnetz" in warning for warning in result["warnings"])


@pytest.mark.asyncio
async def test_unavailable_protocol_probe_is_not_reported_as_safe(external, monkeypatch):
    monkeypatch.setattr(external, "_handshake", AsyncMock(return_value=(_certificate(), "TLSv1.3")))
    monkeypatch.setattr(external, "_weak_protocols", AsyncMock(return_value=([], False)))
    result = await external._certificate("app.example.test", 443, datetime.now(UTC).timestamp())
    assert result["protocol_check_available"] is False
    assert result["status"] == "warning"
    assert any("keine Entwarnung" in warning for warning in result["warnings"])


@pytest.mark.asyncio
async def test_expiry_warning_boundary_is_strictly_less_than_14_days(external, monkeypatch):
    der = _certificate()
    expiry = x509.load_der_x509_certificate(der).not_valid_after_utc.timestamp()
    monkeypatch.setattr(external, "_handshake", AsyncMock(return_value=(der, "TLSv1.3")))
    monkeypatch.setattr(external, "_weak_protocols", AsyncMock(return_value=([], True)))
    boundary = await external._certificate("app.example.test", 443, expiry - 14 * 86400)
    assert not any("14 Tagen" in warning for warning in boundary["warnings"])
    expired = await external._certificate("app.example.test", 443, expiry + 1)
    assert any("abgelaufen" in warning for warning in expired["warnings"])


@pytest.mark.asyncio
async def test_tls_failure_does_not_invent_certificate_details(external, monkeypatch):
    monkeypatch.setattr(external, "_handshake", AsyncMock(side_effect=TimeoutError()))
    monkeypatch.setattr(external, "_weak_protocols", AsyncMock(return_value=([], False)))
    result = await external._certificate("app.example.test", 443, datetime.now(UTC).timestamp())
    assert result["status"] == "unavailable"
    assert result["issuer"] is None
    assert result["hostname_matches"] is None
    assert result["error"]


@pytest.mark.asyncio
async def test_only_explicit_protocol_rejection_is_conclusive(external, monkeypatch):
    rejected = ssl.SSLError("rejected")
    rejected.reason = "TLSV1_ALERT_PROTOCOL_VERSION"
    monkeypatch.setattr(external, "_handshake", AsyncMock(side_effect=rejected))
    monkeypatch.setattr(external.ssl, "HAS_TLSv1", True)
    monkeypatch.setattr(external.ssl, "HAS_TLSv1_1", True)
    assert await external._weak_protocols("app.example.test", 443) == ([], True)
    monkeypatch.setattr(external, "_handshake", AsyncMock(side_effect=ssl.SSLError("no ciphers")))
    assert await external._weak_protocols("app.example.test", 443) == ([], False)


@pytest.mark.asyncio
@pytest.mark.parametrize("version, accepted", [
    (ssl.TLSVersion.TLSv1_2, []),
    (ssl.TLSVersion.TLSv1, ["TLS 1.0", "TLS 1.1"]),
    (ssl.TLSVersion.TLSv1_1, ["TLS 1.1"]),
])
async def test_protocol_probe_overrides_local_protocol_blocks(external, monkeypatch, tmp_path, version, accepted):
    if not ssl.HAS_TLSv1 or not ssl.HAS_TLSv1_1:
        pytest.skip("OpenSSL wurde ohne TLS 1.0 oder TLS 1.1 gebaut")
    der, key = _certificate("localhost", with_key=True)
    cert_path = tmp_path / "certificate.pem"
    key_path = tmp_path / "key.pem"
    cert_path.write_bytes(x509.load_der_x509_certificate(der).public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption(),
    ))
    server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_context.load_cert_chain(cert_path, key_path)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        server_context.minimum_version = version
        server_context.maximum_version = ssl.TLSVersion.TLSv1_2
        server_context.options &= ~(ssl.OP_NO_TLSv1 | ssl.OP_NO_TLSv1_1)
    server_context.set_ciphers("ALL:@SECLEVEL=0")
    unverified_context = external._unverified_context

    def blocked_context():
        context = unverified_context()
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            context.options |= ssl.OP_NO_TLSv1 | ssl.OP_NO_TLSv1_1
        return context

    async def handshake(hostname, port, context):
        client_in, client_out = ssl.MemoryBIO(), ssl.MemoryBIO()
        server_in, server_out = ssl.MemoryBIO(), ssl.MemoryBIO()
        client = context.wrap_bio(client_in, client_out, server_hostname=hostname)
        server = server_context.wrap_bio(server_in, server_out, server_side=True)
        for _ in range(10):
            try:
                client.do_handshake()
                return client.getpeercert(binary_form=True), client.version()
            except ssl.SSLWantReadError:
                pass
            server_in.write(client_out.read())
            try:
                server.do_handshake()
            except ssl.SSLWantReadError:
                pass
            except ssl.SSLError:
                if not server_out.pending:
                    raise
            client_in.write(server_out.read())
        pytest.fail("TLS-Handshake wurde nicht abgeschlossen")

    monkeypatch.setattr(external, "_unverified_context", blocked_context)
    monkeypatch.setattr(external, "_handshake", handshake)
    result = await external._certificate("localhost", 8006, datetime.now(UTC).timestamp())
    assert result["error"] is None
    assert result["weak_protocols"] == accepted
    assert result["protocol_check_available"] is True
    assert not any("vollständig" in warning for warning in result["warnings"])


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", [
    "NO_PROTOCOLS_AVAILABLE", "NO_CIPHERS_AVAILABLE", "SSLV3_ALERT_HANDSHAKE_FAILURE",
])
async def test_local_or_ambiguous_tls_errors_remain_incomplete(external, monkeypatch, reason):
    error = ssl.SSLError(reason)
    error.reason = reason
    monkeypatch.setattr(external, "_handshake", AsyncMock(side_effect=error))
    assert await external._weak_protocols("localhost", 8006) == ([], False)


@pytest.mark.asyncio
async def test_connect_scan_uses_real_local_tcp_listener(external):
    connected = asyncio.Event()

    async def connection(reader, writer):
        connected.set()
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(connection, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    async with server:
        assert await external._connect("127.0.0.1", port) == "open"
        await asyncio.wait_for(connected.wait(), 1)
    assert await external._connect("127.0.0.1", port) == "closed"


@pytest.mark.asyncio
async def test_external_finds_unknown_local_tcp_port(external, monkeypatch):
    connected = asyncio.Event()

    async def connection(reader, writer):
        connected.set()
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(connection, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    connect = external._connect

    async def probe(address, candidate):
        if candidate == port:
            return await connect(address, candidate)
        return "closed"

    monkeypatch.setattr(external, "_connect", probe)
    ctx = _ctx(_host(address="127.0.0.1", credential_port=None))
    async with server:
        result = await external.check_host(ctx, "h1", scan_all_ports=True)
        assert result["open_ports"] == [port]
        await asyncio.wait_for(connected.wait(), 1)
    assert result["status"] == "ok"
    assert result["checked_ports"] == "all"
    assert result["ports_complete"] is True
    ctx.exec.run.assert_not_called()


@pytest.mark.asyncio
async def test_partial_scan_keeps_found_ports_for_comparison(external, monkeypatch):
    previous = {"status": "ok", "open_ports": [22], "checked_ports": [22, 45001]}
    states = dict.fromkeys(range(1, 65536), "unchecked") | {22: "closed", 45001: "open"}
    monkeypatch.setattr(external, "_scan_ports", AsyncMock(return_value=(states, False)))
    result = await external.check_host(_ctx(), "h1", previous, scan_all_ports=True)
    assert result["status"] == "warning"
    assert result["open_ports"] == [45001]
    assert result["ports_complete"] is False
    assert result["checked_ports"] == [22, 45001]
    assert result["error"] is None
    assert result["new_ports"] == [45001]
    assert any("2 von 65535" in warning for warning in result["warnings"])
    assert previous["open_ports"] == [22]


@pytest.mark.asyncio
async def test_scan_timeout_keeps_completed_ports_and_closes_workers(external, monkeypatch):
    active = 0

    async def connect(address, port):
        nonlocal active
        if port == 1:
            return "open"
        active += 1
        try:
            await asyncio.Event().wait()
        finally:
            active -= 1

    monkeypatch.setattr(external, "_connect", connect)
    monkeypatch.setattr(external, "SCAN_TIMEOUT_S", 0.01, raising=False)
    monkeypatch.setattr(external, "MAX_PARALLEL", 2)
    result = await asyncio.wait_for(external._scan_ports("127.0.0.1", [1, 2, 3]), 1)
    assert result == ({1: "open", 2: "unchecked", 3: "unchecked"}, False)
    assert active == 0


@pytest.mark.asyncio
async def test_scan_uses_bounded_worker_tasks(external, monkeypatch):
    tasks = set(asyncio.all_tasks())
    peak = 0

    async def connect(address, port):
        nonlocal peak
        peak = max(peak, len(set(asyncio.all_tasks()) - tasks))
        await asyncio.sleep(0)
        return "closed"

    monkeypatch.setattr(external, "_connect", connect)
    monkeypatch.setattr(external, "MAX_PARALLEL", 2)
    ports = list(range(1, 1001))
    result = await external._scan_ports("127.0.0.1", ports)
    assert result == (dict.fromkeys(ports, "closed"), False)
    assert peak <= 2


@pytest.mark.asyncio
async def test_open_address_does_not_wait_for_second_address(external, monkeypatch):
    answers = [(None, None, None, None, (address, 0)) for address in ("127.0.0.1", "::1", "127.0.0.1")]
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", AsyncMock(return_value=answers))

    async def connect(address, port):
        if address == "127.0.0.1":
            return "open"
        await asyncio.Event().wait()

    monkeypatch.setattr(external, "_connect", connect)
    monkeypatch.setattr(external, "SCAN_TIMEOUT_S", 0.01, raising=False)
    result = await asyncio.wait_for(external._scan_ports("localhost", [45001]), 1)
    assert result == ({45001: "open"}, False)


@pytest.mark.asyncio
async def test_full_port_scan_is_incomplete_when_dns_addresses_are_omitted(external, monkeypatch):
    addresses = ("192.0.2.10", "192.0.2.11", "192.0.2.12")
    answers = [(None, None, None, None, (address, 0)) for address in addresses]
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", AsyncMock(return_value=answers))
    probed_addresses = set()

    async def connect(address, port):
        probed_addresses.add(address)
        return "open" if (address, port) == (addresses[2], 45001) else "closed"

    monkeypatch.setattr(external, "_connect", connect)
    ctx = _ctx(_host(address="server.example.test"))
    result = await external.check_host(ctx, "h1", scan_all_ports=True)

    assert probed_addresses == set(addresses[:2])
    assert result["checked_ports"] == "all"
    assert result["open_ports"] == []
    assert result["ports_complete"] is False
    assert result["status"] == "warning"
    assert any("IP-Adressen begrenzt" in warning for warning in result["warnings"])


@pytest.mark.asyncio
async def test_certificate_check_uses_real_tls_and_sni(external, monkeypatch, tmp_path):
    der, key = _certificate("localhost", with_key=True)
    cert_path = tmp_path / "certificate.pem"
    key_path = tmp_path / "key.pem"
    cert_path.write_bytes(x509.load_der_x509_certificate(der).public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption(),
    ))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert_path, key_path)
    names = []
    context.sni_callback = lambda connection, name, initial: names.append(name)

    async def connection(reader, writer):
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(connection, "127.0.0.1", 0, ssl=context)
    port = server.sockets[0].getsockname()[1]
    monkeypatch.setattr(external, "_weak_protocols", AsyncMock(return_value=([], True)))
    async with server:
        result = await external._certificate("localhost", port, datetime.now(UTC).timestamp())
    assert result["self_signed"] is True
    assert result["hostname_matches"] is True
    assert result["trusted"] is False
    assert result["error"] is None
    assert "localhost" in names


@pytest.mark.asyncio
async def test_scan_limits_concurrent_connections(external, monkeypatch):
    active = 0
    peak = 0

    async def connect(address, port):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0)
        active -= 1
        return "closed"

    monkeypatch.setattr(external, "_connect", connect)
    ports = list(range(1, external.MAX_PARALLEL * 2 + 1))
    result, _ = await external._scan_ports("127.0.0.1", ports)
    assert len(result) == len(ports)
    assert peak == external.MAX_PARALLEL


@pytest.mark.asyncio
async def test_cancellation_is_propagated(external, monkeypatch):
    monkeypatch.setattr(external, "_scan_ports", AsyncMock(side_effect=asyncio.CancelledError()))
    with pytest.raises(asyncio.CancelledError):
        await external.check_host(_ctx(), "h1")


@pytest.mark.asyncio
async def test_drop_host_keeps_comparable_partial_result(external, monkeypatch):
    monkeypatch.setattr(external, "SCAN_TIMEOUT_S", 0.03)
    monkeypatch.setattr(external, "MAX_PARALLEL", 2)
    opened = {2222}
    active: set[int] = set()

    async def connect(address, port):
        active.add(port)
        try:
            if port in opened:
                return "open"
            await asyncio.sleep(0.005)
            return "filtered"
        finally:
            active.remove(port)

    monkeypatch.setattr(external, "_connect", connect)
    ctx = _ctx(_host(address="127.0.0.1"))
    first = await external.check_host(ctx, "h1", scan_all_ports=True)
    assert first["status"] == "warning"
    assert first["open_ports"] == [2222]
    assert not active
    opened.add(1)
    second = await external.check_host(ctx, "h1", first, scan_all_ports=True)
    assert second["new_ports"] == [1]
    assert not active


@pytest.mark.asyncio
async def test_host_budget_allows_slow_catalog_scan_and_certificates(external, monkeypatch):
    timeout = asyncio.timeout
    scale = 0.01
    monkeypatch.setattr(external.asyncio, "timeout", lambda seconds: timeout(seconds * scale))

    async def services(*args):
        await asyncio.sleep(external.CATALOG_TIMEOUT_S * scale)
        return [{"port": 10000 + n, "scheme": "https"} for n in range(external.MAX_CERTIFICATES)], [], True

    async def scan(*args, **kwargs):
        await asyncio.sleep(external.SCAN_TIMEOUT_S * scale)
        return {22: "open"}, False

    async def certificate(*args):
        await asyncio.sleep(4 * (external.TLS_TIMEOUT_S + 0.25) * scale)
        return {"status": "ok"}

    monkeypatch.setattr(external, "_services", services)
    monkeypatch.setattr(external, "_scan_ports", scan)
    monkeypatch.setattr(external, "_certificate", certificate)
    result = await external.check_host(_ctx(), "h1")
    assert len(result["certificates"]) == external.MAX_CERTIFICATES
    assert result["error"] is None
    certificate_budget = math.ceil(external.MAX_CERTIFICATES / 2) * 4 * (external.TLS_TIMEOUT_S + 0.25)
    assert external.HOST_TIMEOUT_S > external.CATALOG_TIMEOUT_S + external.SCAN_TIMEOUT_S + certificate_budget


@pytest.mark.asyncio
async def test_full_scan_baseline_is_compact_and_can_be_compared(external, monkeypatch):
    states = dict.fromkeys(range(1, 65536), "closed")
    scan = AsyncMock(return_value=(states, False))
    monkeypatch.setattr(external, "_scan_ports", scan)
    first = await external.check_host(_ctx(), "h1", scan_all_ports=True)
    assert len(json.dumps(first["checked_ports"])) < 100
    states[65000] = "open"
    second = await external.check_host(_ctx(), "h1", first, scan_all_ports=True)
    assert second["new_ports"] == [65000]


@pytest.mark.asyncio
async def test_default_scan_remains_limited_and_low_concurrency(external, monkeypatch):
    active = 0
    peak = 0
    ports = set()

    async def connect(address, port):
        nonlocal active, peak
        ports.add(port)
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0)
        active -= 1
        return "closed"

    monkeypatch.setattr(external, "_connect", connect)
    result = await external.check_host(_ctx(_host(address="127.0.0.1")), "h1")
    assert result["status"] == "ok"
    assert {22, 443, 2222} <= ports
    assert len(ports) <= 128
    assert peak <= 4


@pytest.mark.asyncio
@pytest.mark.parametrize("previous", [None, {"status": "ok", "open_ports": [22], "checked_ports": [22]}])
async def test_partial_warning_explains_cause_and_next_step(external, monkeypatch, previous):
    states = dict.fromkeys(range(1, 65536), "unchecked") | {22: "open"}
    monkeypatch.setattr(external, "_scan_ports", AsyncMock(return_value=(states, False)))
    result = await external.check_host(_ctx(), "h1", previous, scan_all_ports=True)
    message = " ".join(result["warnings"])
    assert "Firewall" in message
    assert "Prüfe" in message
    assert "Teilergebnis" in message
    assert result["error"] is None


@pytest.mark.asyncio
async def test_first_failed_scan_does_not_claim_existing_baseline(external, monkeypatch):
    monkeypatch.setattr(external, "_scan_ports", AsyncMock(return_value=({22: "unknown"}, False)))
    result = await external.check_host(_ctx(), "h1")
    assert "bleibt erhalten" not in result["error"]


@pytest.mark.asyncio
async def test_cancelling_host_check_closes_scan_workers(external, monkeypatch):
    entered = asyncio.Event()
    active = 0

    async def connect(address, port):
        nonlocal active
        active += 1
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            active -= 1

    monkeypatch.setattr(external, "_connect", connect)
    task = asyncio.create_task(external.check_host(_ctx(_host(address="127.0.0.1")), "h1"))
    try:
        await asyncio.wait_for(entered.wait(), 1)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert active == 0
