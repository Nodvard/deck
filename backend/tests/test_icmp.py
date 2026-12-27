"""Ping-Antworten, fehlende Rechte und Zeitgrenzen ohne echte Netzwerkziele."""

import asyncio
import errno
import os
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
@pytest.mark.parametrize("answers,step,code,loss", [
    ([True], "send", errno.EPERM, 0.0),
    ([True], "receive", errno.EIO, 0.0),
    ([True, False], "send", errno.EPERM, 50.0),
    ([False, True], "receive", errno.EIO, 50.0),
    ([True], "send", errno.ENETUNREACH, 0.0),
    ([False], "receive", errno.EIO, None),
    ([], "send", errno.EPERM, None),
])
async def test_datagram_socket_error(monkeypatch, answers, step, code, loss):
    loop = asyncio.get_running_loop()
    packets = []

    async def send(sock, packet):
        if step == "send" and len(packets) == len(answers):
            raise OSError(code, os.strerror(code))
        packets.append(packet)

    async def receive(sock, size):
        sequence = len(packets) - 1
        if sequence == len(answers):
            raise OSError(code, os.strerror(code))
        if not answers[sequence]:
            raise TimeoutError
        return struct.pack("!BBHHH", 0, 0, 0, 123, sequence) + packets[-1][8:]

    monkeypatch.setattr(icmp.socket, "socket", MagicMock())
    monkeypatch.setattr(loop, "sock_connect", AsyncMock())
    monkeypatch.setattr(loop, "sock_sendall", send)
    monkeypatch.setattr(loop, "sock_recv", receive)
    assert await icmp._datagram(socket.AF_INET, ("192.0.2.1", 0)) == loss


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
async def test_empty_dns_answer_counts_as_unresolved(monkeypatch):
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(loop, "getaddrinfo", AsyncMock(return_value=[]))
    assert await icmp.probe("server.example") is icmp.PingError.UNRESOLVED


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


V4 = (socket.AF_INET, socket.SOCK_DGRAM, 0, "", ("192.0.2.1", 0))
V4_OTHER = (socket.AF_INET, socket.SOCK_DGRAM, 0, "", ("192.0.2.2", 0))
V6 = (socket.AF_INET6, socket.SOCK_DGRAM, 0, "", ("2001:db8::1", 0, 0, 0))


def _linux_addresses(monkeypatch, addresses, losses):
    """Ein Name mit mehreren Adressen; `losses` nennt den Messwert je Adresse."""
    asked = []

    async def datagram(family, endpoint):
        asked.append(endpoint[0])
        return losses[endpoint[0]]

    monkeypatch.setattr(icmp.sys, "platform", "linux")
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", AsyncMock(return_value=addresses))
    monkeypatch.setattr(icmp, "_datagram", datagram)
    return asked


@pytest.mark.asyncio
@pytest.mark.parametrize("addresses,losses,expected", [
    ([V6, V4], (100.0, 0.0), 0.0),
    ([V4, V6], (100.0, 0.0), 0.0),
    ([V4, V4_OTHER], (100.0, 33.3), 33.3),
    ([V6, V4], (None, 0.0), 0.0),
    ([V4, V4_OTHER, V6], (100.0, None, 0.0), 0.0),
    ([V4, V6], (100.0, 100.0), 100.0),
    ([V4, V6], (100.0, None), 100.0),
    ([V6, V4], (None, 100.0), 100.0),
    ([V6, V4], (None, None), None),
    ([V4, V6], (100.0, icmp.PingError.TIMEOUT), icmp.PingError.TIMEOUT),
    ([V6, V4], (icmp.PingError.TIMEOUT, 100.0), icmp.PingError.TIMEOUT),
    ([V6, V4], (None, icmp.PingError.TIMEOUT), icmp.PingError.TIMEOUT),
    ([V6, V4], (icmp.PingError.TIMEOUT, 0.0), 0.0),
])
async def test_a_name_is_down_only_if_no_address_answers(monkeypatch, addresses, losses, expected):
    by_address = {entry[4][0]: loss for entry, loss in zip(addresses, losses, strict=True)}
    asked = _linux_addresses(monkeypatch, addresses, by_address)
    assert await icmp.probe("server.example") == expected
    assert asked == list(by_address)


@pytest.mark.asyncio
@pytest.mark.parametrize("loss", [0.0, 33.3])
async def test_other_addresses_are_only_asked_without_an_answer(monkeypatch, loss):
    asked = _linux_addresses(monkeypatch, [V4, V6], {"192.0.2.1": loss, "2001:db8::1": 0.0})
    assert await icmp.probe("server.example") == loss
    assert asked == ["192.0.2.1"]


@pytest.mark.asyncio
async def test_repeated_addresses_are_measured_once(monkeypatch):
    asked = _linux_addresses(monkeypatch, [V4, V4, V6, V6], {"192.0.2.1": 100.0, "2001:db8::1": 100.0})
    assert await icmp.probe("server.example") == 100.0
    assert asked == ["192.0.2.1", "2001:db8::1"]


@pytest.mark.asyncio
async def test_remaining_addresses_are_measured_together(monkeypatch):
    _linux_addresses(monkeypatch, [V4, V4_OTHER, V6], {})
    together = asyncio.Barrier(2)

    async def datagram(family, endpoint):
        if endpoint[0] != "192.0.2.1":
            await together.wait()
        return 100.0

    monkeypatch.setattr(icmp, "_datagram", datagram)
    async with asyncio.timeout(5):
        assert await icmp.probe("server.example") == 100.0


@pytest.mark.asyncio
async def test_an_answer_ends_the_other_measurements(monkeypatch):
    _linux_addresses(monkeypatch, [V4, V4_OTHER, V6], {})
    stopped = []

    async def datagram(family, endpoint):
        if endpoint[0] != "2001:db8::1":
            return 100.0 if endpoint[0] == "192.0.2.1" else 0.0
        try:
            await asyncio.Event().wait()
        finally:
            stopped.append(endpoint[0])

    monkeypatch.setattr(icmp, "_datagram", datagram)
    async with asyncio.timeout(5):
        assert await icmp.probe("server.example") == 0.0
    assert stopped == ["2001:db8::1"]


@pytest.mark.asyncio
async def test_unfinished_addresses_time_out_without_an_outage(monkeypatch):
    _linux_addresses(monkeypatch, [V4, V4_OTHER, V6], {})
    monkeypatch.setattr(icmp, "ADDRESS_BUDGET_S", 0.05, raising=False)
    stopped = []

    async def datagram(family, endpoint):
        if endpoint == V4[4]:
            return 100.0
        try:
            await asyncio.Event().wait()
        finally:
            stopped.append(endpoint)

    monkeypatch.setattr(icmp, "_datagram", datagram)
    async with asyncio.timeout(5):
        assert await icmp.probe("server.example") is icmp.PingError.TIMEOUT
    assert set(stopped) == {V4_OTHER[4], V6[4]}


@pytest.mark.asyncio
async def test_measurements_of_all_names_share_one_limit(monkeypatch):
    addresses = [(socket.AF_INET, socket.SOCK_DGRAM, 0, "", (f"192.0.2.{n}", 0)) for n in range(1, 6)]
    _linux_addresses(monkeypatch, addresses, {})
    running = peak = 0

    async def datagram(family, endpoint):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.01)
        running -= 1
        return 100.0

    monkeypatch.setattr(icmp, "_datagram", datagram)
    assert await asyncio.gather(*(icmp.probe("server.example") for _ in range(10))) == [100.0] * 10
    assert peak == 10


@pytest.mark.asyncio
@pytest.mark.parametrize("platform,first,output", [
    ("win32", V6, b"Reply: bytes=32 TTL=64\nReply: bytes=32 TTL=64\nReply: bytes=32 TTL=64\n(0% loss)"),
    ("darwin", V4_OTHER, b"3 packets transmitted, 3 packets received, 0% packet loss"),
], ids=["windows-ipv6-first-then-answer", "macos-first-times-out-then-answer"])
async def test_platform_program_tries_the_next_address(monkeypatch, platform, first, output):
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(icmp.sys, "platform", platform)
    monkeypatch.setattr(loop, "getaddrinfo", AsyncMock(return_value=[first, V4]))
    monkeypatch.setattr(icmp.shutil, "which", lambda _: "/usr/bin/ping")
    hanging = MagicMock(returncode=None)
    hanging.communicate = AsyncMock(side_effect=[TimeoutError, (b"", b"")])
    answering = MagicMock(returncode=0)
    answering.communicate = AsyncMock(return_value=(output, b""))

    async def spawn(*args, **_kwargs):
        return answering if args[-1] == "192.0.2.1" else hanging

    monkeypatch.setattr(icmp.asyncio, "create_subprocess_exec", spawn)
    assert await icmp.probe("server.example") == 0.0


def _linux_failures(monkeypatch, addresses, failures):
    """Ein Name ohne Antworten; `failures` nennt je Adresse Schritt und Fehlercode, an dem sie scheitert."""
    loop = asyncio.get_running_loop()
    targets = {}

    def fail(sock, step):
        where, code = failures.get(targets[sock], (None, None))
        if where == step:
            raise OSError(code, os.strerror(code))

    def open_socket(*_args):
        sock = MagicMock()
        sock.__enter__.return_value = sock
        return sock

    async def connect(sock, endpoint):
        targets[sock] = endpoint[0]
        fail(sock, "connect")

    async def send(sock, _packet):
        fail(sock, "send")

    async def receive(sock, _size):
        fail(sock, "receive")
        raise TimeoutError

    monkeypatch.setattr(icmp.sys, "platform", "linux")
    monkeypatch.setattr(loop, "getaddrinfo", AsyncMock(return_value=addresses))
    monkeypatch.setattr(icmp.socket, "socket", open_socket)
    monkeypatch.setattr(loop, "sock_connect", connect)
    monkeypatch.setattr(loop, "sock_sendall", send)
    monkeypatch.setattr(loop, "sock_recv", receive)


BLOCKED = ("send", errno.EPERM)
NO_ROUTE = ("connect", errno.ENETUNREACH)


@pytest.mark.asyncio
@pytest.mark.parametrize("addresses", [[V4, V6], [V6, V4]], ids=["ipv4-first", "ipv6-first"])
async def test_no_route_next_to_an_unmeasurable_address_is_no_outage(monkeypatch, addresses):
    _linux_failures(monkeypatch, addresses, {"192.0.2.1": BLOCKED, "2001:db8::1": NO_ROUTE})
    assert await icmp.probe("server.example") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("addresses,failures", [
    ([V4, V6], {"192.0.2.1": BLOCKED, "2001:db8::1": ("connect", errno.EHOSTUNREACH)}),
    ([V6, V4], {"192.0.2.1": BLOCKED, "2001:db8::1": ("connect", errno.EHOSTUNREACH)}),
    ([V4, V6], {"192.0.2.1": BLOCKED, "2001:db8::1": ("send", errno.EHOSTUNREACH)}),
    ([V4, V6], {"192.0.2.1": BLOCKED, "2001:db8::1": ("receive", errno.EHOSTUNREACH)}),
    ([V4, V6], {"192.0.2.1": BLOCKED, "2001:db8::1": ("send", errno.ENETUNREACH)}),
    ([V6], {"2001:db8::1": NO_ROUTE}),
    ([V4, V6], {"2001:db8::1": NO_ROUTE}),
    ([V4, V6], {"192.0.2.1": NO_ROUTE, "2001:db8::1": NO_ROUTE}),
], ids=[
    "host-unreachable-on-connect", "host-unreachable-on-connect-ipv6-first", "host-unreachable-on-send",
    "host-unreachable-on-receive", "network-unreachable-on-send", "single-address-without-route",
    "silent-address-next-to-one-without-route", "no-address-has-a-route",
])
async def test_unreachable_addresses_still_count_as_loss(monkeypatch, addresses, failures):
    _linux_failures(monkeypatch, addresses, failures)
    assert await icmp.probe("server.example") == 100.0
