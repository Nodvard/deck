"""Ping-Antworten, fehlende Rechte und Zeitgrenzen ohne echte Netzwerkziele."""

import asyncio
import socket
import struct
from unittest.mock import AsyncMock, MagicMock

import pytest
from nodvard_deck.services import icmp


@pytest.mark.asyncio
@pytest.mark.parametrize("family", [socket.AF_INET, socket.AF_INET6])
@pytest.mark.parametrize("answers,loss", [([True, True, True], 0.0), ([True, False, True], 33.3),
                                         ([False, False, False], 100.0)])
async def test_datagram_counts_only_matching_replies(monkeypatch, family, answers, loss):
    loop = asyncio.get_running_loop()
    sock = MagicMock()
    sock.__enter__.return_value = sock
    factory = MagicMock(return_value=sock)
    sent = []

    async def send(_sock, packet):
        sent.append(packet)

    async def receive(_sock, size):
        if not answers[len(sent) - 1]:
            raise TimeoutError
        packet = sent[-1]
        reply = 0 if family == socket.AF_INET else 129
        return struct.pack("!BBHHH", reply, 0, 0, 123, len(sent) - 1) + packet[8:]

    monkeypatch.setattr(icmp.socket, "socket", factory)
    monkeypatch.setattr(loop, "sock_connect", AsyncMock())
    monkeypatch.setattr(loop, "sock_sendall", AsyncMock(side_effect=send))
    monkeypatch.setattr(loop, "sock_recv", AsyncMock(side_effect=receive))
    address = ("192.0.2.1", 0) if family == socket.AF_INET else ("2001:db8::1", 0, 0, 0)
    assert await icmp._datagram(family, address) == loss
    protocol = socket.IPPROTO_ICMP if family == socket.AF_INET else socket.IPPROTO_ICMPV6
    factory.assert_called_once_with(family, socket.SOCK_DGRAM, protocol)
    assert len(sent) == 3
    sock.__exit__.assert_called_once()


@pytest.mark.asyncio
async def test_linux_needs_no_ping_program_and_permission_denied_means_fallback(monkeypatch):
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(icmp.sys, "platform", "linux")
    monkeypatch.setattr(loop, "getaddrinfo", AsyncMock(return_value=[
        (socket.AF_INET, socket.SOCK_DGRAM, 0, "", ("192.0.2.1", 0)),
    ]))
    monkeypatch.setattr(icmp.socket, "socket", MagicMock(side_effect=PermissionError))
    executable = MagicMock(side_effect=AssertionError("Linux braucht kein Ping-Programm"))
    monkeypatch.setattr(icmp.shutil, "which", executable)
    assert await icmp.probe("server.example") is None
    executable.assert_not_called()


@pytest.mark.asyncio
async def test_foreign_or_delayed_echo_does_not_count(monkeypatch):
    loop = asyncio.get_running_loop()
    sock = MagicMock()
    sock.__enter__.return_value = sock
    monkeypatch.setattr(icmp.socket, "socket", MagicMock(return_value=sock))
    monkeypatch.setattr(loop, "sock_connect", AsyncMock())
    monkeypatch.setattr(loop, "sock_sendall", AsyncMock())
    receive = AsyncMock(side_effect=[
        b"\x00\x00" + b"\x00" * 14, TimeoutError,
        b"\x00\x00" + b"\x00" * 14, TimeoutError,
        b"\x00\x00" + b"\x00" * 14, TimeoutError,
    ])
    monkeypatch.setattr(loop, "sock_recv", receive)
    assert await icmp._datagram(socket.AF_INET, ("192.0.2.1", 0)) == 100.0
    assert receive.await_count == 6


@pytest.mark.asyncio
async def test_cancellation_closes_the_socket(monkeypatch):
    loop = asyncio.get_running_loop()
    sock = MagicMock()
    sock.__enter__.return_value = sock
    monkeypatch.setattr(icmp.socket, "socket", MagicMock(return_value=sock))
    monkeypatch.setattr(loop, "sock_connect", AsyncMock())
    monkeypatch.setattr(loop, "sock_sendall", AsyncMock())
    monkeypatch.setattr(loop, "sock_recv", AsyncMock(side_effect=asyncio.CancelledError))
    with pytest.raises(asyncio.CancelledError):
        await icmp._datagram(socket.AF_INET, ("192.0.2.1", 0))
    sock.__exit__.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("platform,output,code,loss", [
    ("darwin", b"3 packets transmitted, 2 packets received, 33.3% packet loss", 0, 33.3),
    ("darwin", b"3 packets transmitted, 0 packets received, 100% packet loss", 1, 100.0),
    ("darwin", b"Operation not permitted", 2, None),
    ("win32", b"Reply: bytes=32 TTL=64\nReply: bytes=32 TTL=64\n(33% loss)", 0, 33.3),
    ("win32", b"Destination host unreachable\n(0% loss)", 0, 100.0),
    ("win32", b"Allgemeiner Fehler", 1, None),
])
async def test_platform_output_and_failures(monkeypatch, platform, output, code, loss):
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(icmp.sys, "platform", platform)
    monkeypatch.setattr(loop, "getaddrinfo", AsyncMock(return_value=[
        (socket.AF_INET, socket.SOCK_DGRAM, 0, "", ("192.0.2.1", 0)),
    ]))
    monkeypatch.setattr(icmp.shutil, "which", lambda _: "/usr/bin/ping")
    process = MagicMock(returncode=code)
    process.communicate = AsyncMock(return_value=(output, b""))
    spawn = AsyncMock(return_value=process)
    monkeypatch.setattr(icmp.asyncio, "create_subprocess_exec", spawn)
    assert await icmp.probe("server.example") == loss
    args = spawn.call_args.args
    assert args[0] == "/usr/bin/ping" and args[-1] == "192.0.2.1"
    assert "sudo" not in args and "shell" not in spawn.call_args.kwargs


@pytest.mark.asyncio
async def test_missing_program_means_fallback(monkeypatch):
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(icmp.sys, "platform", "darwin")
    monkeypatch.setattr(loop, "getaddrinfo", AsyncMock(return_value=[
        (socket.AF_INET, socket.SOCK_DGRAM, 0, "", ("192.0.2.1", 0)),
    ]))
    monkeypatch.setattr(icmp.shutil, "which", lambda _: None)
    assert await icmp.probe("192.0.2.1") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("failure,reason", [(socket.gaierror, icmp.PingError.UNRESOLVED), (TimeoutError, icmp.PingError.TIMEOUT)])
async def test_dns_failure_has_a_reason(monkeypatch, failure, reason):
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(loop, "getaddrinfo", AsyncMock(side_effect=failure))
    result = await icmp.probe("server.example")
    assert result is reason


@pytest.mark.asyncio
async def test_platform_timeout_has_a_reason_and_stops_the_process(monkeypatch):
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(icmp.sys, "platform", "darwin")
    monkeypatch.setattr(loop, "getaddrinfo", AsyncMock(return_value=[
        (socket.AF_INET, socket.SOCK_DGRAM, 0, "", ("192.0.2.1", 0)),
    ]))
    monkeypatch.setattr(icmp.shutil, "which", lambda _: "/usr/bin/ping")
    process = MagicMock(returncode=None)
    process.communicate = AsyncMock(side_effect=[TimeoutError, (b"", b"")])
    monkeypatch.setattr(icmp.asyncio, "create_subprocess_exec", AsyncMock(return_value=process))
    result = await icmp.probe("server.example")
    process.kill.assert_called_once()
    assert process.communicate.await_count == 2
    assert result is icmp.PingError.TIMEOUT


@pytest.mark.asyncio
async def test_cancellation_stops_the_platform_program(monkeypatch):
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(icmp.sys, "platform", "darwin")
    monkeypatch.setattr(loop, "getaddrinfo", AsyncMock(return_value=[
        (socket.AF_INET, socket.SOCK_DGRAM, 0, "", ("192.0.2.1", 0)),
    ]))
    monkeypatch.setattr(icmp.shutil, "which", lambda _: "/usr/bin/ping")
    process = MagicMock(returncode=None)
    started = asyncio.Event()
    calls = 0

    async def communicate():
        nonlocal calls
        calls += 1
        if calls == 1:
            started.set()
            await asyncio.sleep(30)
        return b"", b""

    process.communicate = communicate
    monkeypatch.setattr(icmp.asyncio, "create_subprocess_exec", AsyncMock(return_value=process))
    task = asyncio.create_task(icmp.probe("192.0.2.1"))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    process.kill.assert_called_once()
    assert calls == 2
