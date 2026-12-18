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


class PingError(Enum):
    UNRESOLVED = 1.0
    TIMEOUT = 2.0


type ProbeResult = float | PingError | None


def _packet(kind: int, sequence: int, payload: bytes) -> bytes:
    packet = struct.pack("!BBHHH", kind, 0, 0, 0, sequence) + payload
    total = sum(struct.unpack(f"!{len(packet) // 2}H", packet))
    total = (total & 0xFFFF) + (total >> 16)
    total = (total & 0xFFFF) + (total >> 16)
    return packet[:2] + struct.pack("!H", (~total) & 0xFFFF) + packet[4:]


async def _datagram(family: int, address: tuple) -> float | None:
    protocol = socket.IPPROTO_ICMP if family == socket.AF_INET else socket.IPPROTO_ICMPV6
    kind, reply = (8, 0) if family == socket.AF_INET else (128, 129)
    loop = asyncio.get_running_loop()
    received = 0
    try:
        with socket.socket(family, socket.SOCK_DGRAM, protocol) as sock:
            sock.setblocking(False)
            await loop.sock_connect(sock, address)
            for sequence in range(PACKETS):
                payload = secrets.token_bytes(8)
                try:
                    await loop.sock_sendall(sock, _packet(kind, sequence, payload))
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
                        raise
        return round(100 * (PACKETS - received) / PACKETS, 1)
    except PermissionError:
        return None
    except OSError as exc:
        if exc.errno in (errno.ENETUNREACH, errno.EHOSTUNREACH):
            return 100.0
        return None


async def probe(address: str) -> ProbeResult:
    process = None
    try:
        addresses = await asyncio.wait_for(
            asyncio.get_running_loop().getaddrinfo(address, None, type=socket.SOCK_DGRAM), timeout=3,
        )
        if sys.platform == "linux":
            family, _, _, _, endpoint = addresses[0]
            return await _datagram(family, endpoint)
        executable = shutil.which("ping")
        if executable is None:
            return None
        target = str(ipaddress.ip_address(addresses[0][4][0]))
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
    except socket.gaierror:
        return PingError.UNRESOLVED
    except TimeoutError:
        return PingError.TIMEOUT
    except (OSError, ValueError):
        return None
    finally:
        if process is not None and process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            await process.communicate()
