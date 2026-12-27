"""Ping ohne zusätzliche Rechte."""

from __future__ import annotations

import asyncio
import contextlib
import errno
import ipaddress
import os
import re
import secrets
import shutil
import socket
import struct
import sys
from enum import Enum

PACKETS = 3
MAX_PARALLEL = 10  # Einzelne Adressmessungen über alle Server hinweg.
ADDRESS_BUDGET_S = 20

_slots: tuple[asyncio.AbstractEventLoop, asyncio.Semaphore] | None = None


class PingError(Enum):
    UNRESOLVED = 1.0
    TIMEOUT = 2.0


class _Route(Enum):
    """Der Deck-Rechner hat schon beim Verbinden keine Route zur Adresse, gemessen wurde also nichts."""

    MISSING = 0


type ProbeResult = float | PingError | None


def _packet(kind: int, sequence: int, payload: bytes) -> bytes:
    packet = struct.pack("!BBHHH", kind, 0, 0, 0, sequence) + payload
    total = sum(struct.unpack(f"!{len(packet) // 2}H", packet))
    total = (total & 0xFFFF) + (total >> 16)
    total = (total & 0xFFFF) + (total >> 16)
    return packet[:2] + struct.pack("!H", (~total) & 0xFFFF) + packet[4:]


async def _datagram(family: int, address: tuple) -> float | _Route | None:
    protocol = socket.IPPROTO_ICMP if family == socket.AF_INET else socket.IPPROTO_ICMPV6
    kind, reply = (8, 0) if family == socket.AF_INET else (128, 129)
    loop = asyncio.get_running_loop()
    measured = received = 0
    try:
        with socket.socket(family, socket.SOCK_DGRAM, protocol) as sock:
            sock.setblocking(False)
            await loop.sock_connect(sock, address)
            for sequence in range(PACKETS):
                payload = secrets.token_bytes(8)
                sent = False
                try:
                    await loop.sock_sendall(sock, _packet(kind, sequence, payload))
                    sent = True
                    async with asyncio.timeout(1):
                        while True:
                            answer = await loop.sock_recv(sock, 1024)
                            if (len(answer) == 16 and answer[0] == reply
                                    and struct.unpack("!H", answer[6:8])[0] == sequence
                                    and answer[8:] == payload):
                                received += 1
                                break
                except TimeoutError:
                    pass
                except OSError as exc:
                    if exc.errno not in (errno.ECONNREFUSED, errno.ENETUNREACH, errno.EHOSTUNREACH):
                        if received:
                            break
                        raise
                if sent:
                    measured += 1
        if not measured:
            return 100.0
        return round(100 * (measured - received) / measured, 1)
    except PermissionError:
        return None
    except OSError as exc:
        if exc.errno == errno.ENETUNREACH:
            return _Route.MISSING
        if exc.errno == errno.EHOSTUNREACH:
            return 100.0
        return None


async def _measure(family: int, endpoint: tuple) -> ProbeResult | _Route:
    process = None
    try:
        if sys.platform == "linux":
            return await _datagram(family, endpoint)
        executable = shutil.which("ping")
        if executable is None:
            return None
        target = str(ipaddress.ip_address(endpoint[0]))
        if sys.platform == "win32":
            if ":" in target:
                return None
            args = ["-n", str(PACKETS), "-w", "1000", target]
        elif sys.platform == "darwin":
            args = ["-n", "-c", str(PACKETS), "-W", "1000", target]
        else:
            return None
        process = await asyncio.create_subprocess_exec(
            executable, *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            env={**os.environ, "LC_ALL": "C"},
        )
        stdout, _ = await asyncio.wait_for(process.communicate(), timeout=7)
        output = stdout.decode(errors="replace")
        if process.returncode not in (0, 1):
            return None
        if sys.platform == "win32":
            match = re.search(r"\((\d+)%", output)
            replies = len(re.findall(r"TTL=\d+", output, re.IGNORECASE))
            return round(100 * (PACKETS - replies) / PACKETS, 1) if match and replies <= PACKETS else None
        match = re.search(r"(\d+) packets transmitted,\s*(\d+)(?: packets)? received", output)
        if match and int(match[1]) == PACKETS and 0 <= int(match[2]) <= PACKETS:
            return round(100 * (PACKETS - int(match[2])) / PACKETS, 1)
        return None
    except TimeoutError:
        return PingError.TIMEOUT
    except (OSError, ValueError):
        return None
    finally:
        if process is not None and process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            await process.communicate()


def _semaphore() -> asyncio.Semaphore:
    global _slots
    loop = asyncio.get_running_loop()
    if _slots is None or _slots[0] is not loop:
        _slots = (loop, asyncio.Semaphore(MAX_PARALLEL))
    return _slots[1]


def _answered(result: ProbeResult | _Route) -> bool:
    return isinstance(result, float) and result < 100


async def _resolve(address: str) -> list[tuple[int, tuple]] | PingError | None:
    try:
        found = await asyncio.wait_for(
            asyncio.get_running_loop().getaddrinfo(address, None, type=socket.SOCK_DGRAM), timeout=3,
        )
    except socket.gaierror:
        return PingError.UNRESOLVED
    except TimeoutError:
        return PingError.TIMEOUT
    except (OSError, ValueError):
        return None
    if not found:
        return PingError.UNRESOLVED
    return list(dict.fromkeys((family, endpoint) for family, _, _, _, endpoint in found))


async def probe(address: str) -> ProbeResult:
    """Paketverlust in Prozent. Ein Name mit mehreren Adressen gilt erst als stumm, wenn keine davon antwortet."""
    slots = _semaphore()
    async with slots:
        addresses = await _resolve(address)
        if not isinstance(addresses, list):
            return addresses
        first, *others = addresses
        result = await _measure(*first)
    if _answered(result) or not others:
        return 100.0 if result is _Route.MISSING else result

    results = [result]
    remaining = iter(others)

    async def measure_next() -> ProbeResult | _Route:
        for endpoint in remaining:
            async with slots:
                loss = await _measure(*endpoint)
            if _answered(loss):
                return loss
            results.append(loss)
        return None

    # Jeder Server reiht höchstens zwei Folgemessungen gleichzeitig ein.
    tasks = [asyncio.create_task(measure_next()) for _ in range(min(2, len(others)))]
    try:
        for finished in asyncio.as_completed(tasks, timeout=ADDRESS_BUDGET_S):
            loss = await finished
            if _answered(loss):
                return loss
    except TimeoutError:
        return PingError.TIMEOUT
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    # Eine abgebrochene Messung kann noch eine Antwort verdeckt haben, also steht kein Ausfall fest.
    if PingError.TIMEOUT in results:
        return PingError.TIMEOUT
    # Eine hier nicht messbare Adresse (z. B. Ping blockiert) verdeckt den Ausfall der gemessenen nicht.
    measured = next((loss for loss in results if isinstance(loss, float)), None)
    if measured is not None:
        return measured
    # Ohne Route wurde nichts gemessen, neben einer nicht messbaren Adresse steht damit kein Ausfall fest.
    return None if None in results else 100.0
