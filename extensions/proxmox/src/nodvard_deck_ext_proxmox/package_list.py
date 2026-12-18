"""Paketlisten blockweise lesen."""

from __future__ import annotations

import asyncio
import codecs
import json

import httpx

MAX_BYTES = 64 * 1024 * 1024
MAX_MEMORY = 32 * 1024 * 1024
READ_SECONDS = 60.0
SIZE_LIMIT = "Größenlimit für die Paketliste erreicht."
TIME_LIMIT = "Zeitlimit für die Paketliste erreicht."
INCOMPLETE = "Paketliste unvollständig."


def partial_package_note(loaded: int, total: int | None, reason: str) -> str:
    if total is None:
        count = f"{loaded} {'Paket' if loaded == 1 else 'Pakete'}"
    else:
        count = f"{loaded} von {total} {'Paket' if total == 1 else 'Paketen'}"
    retry = " Versuch es später erneut." if reason == TIME_LIMIT else ""
    return f"{reason} {count} gelesen.{retry}"


class PackageList(list):
    complete = False
    total: int | None = None
    problem = INCOMPLETE

    @property
    def note(self) -> str | None:
        if self.complete:
            return None
        return partial_package_note(len(self), self.total, self.problem)


class _Parser:
    def __init__(self, max_item_bytes: int) -> None:
        self.packages = PackageList()
        self.buffer = ""
        self.state = "object"
        self.key = ""
        self.seen_data = False
        self.count = 0
        self.memory = 0
        self.max_item_bytes = max_item_bytes
        self.decoder = json.JSONDecoder()

    def feed(self, text: str) -> bool:
        self.buffer += text
        while True:
            self.buffer = self.buffer.lstrip()
            if not self.buffer:
                return True
            char = self.buffer[0]
            if self.state == "done":
                raise ValueError
            if self.state in ("object", "colon", "array"):
                expected = {"object": "{", "colon": ":", "array": "["}[self.state]
                if char != expected:
                    raise ValueError
                self.buffer = self.buffer[1:]
                self.state = {"object": "key", "colon": "array" if self.key == "data" else "value", "array": "item"}[self.state]
            elif self.state in ("key", "next_key", "value", "item", "next_item"):
                if self.state == "key" and char == "}":
                    self.buffer = self.buffer[1:]
                    self.state = "done"
                    continue
                if self.state == "item" and char == "]":
                    self.buffer = self.buffer[1:]
                    self.state = "member_end"
                    continue
                try:
                    value, end = self.decoder.raw_decode(self.buffer)
                except json.JSONDecodeError:
                    return len(self.buffer.encode("utf-8")) <= self.max_item_bytes
                if char in "-0123456789":
                    if end == len(self.buffer) or self.buffer[end] in ".eE":
                        return len(self.buffer.encode("utf-8")) <= self.max_item_bytes
                    if self.buffer[end] not in " \t\r\n,}":
                        raise ValueError
                if len(self.buffer[:end].encode("utf-8")) > self.max_item_bytes:
                    return False
                if self.state in ("key", "next_key"):
                    if not isinstance(value, str) or (value == "data" and self.seen_data):
                        raise ValueError
                    self.key = value
                    self.seen_data = self.seen_data or value == "data"
                    self.state = "colon"
                elif self.state == "value":
                    if self.key == "total" and isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                        self.packages.total = value
                    self.state = "member_end"
                else:
                    if not isinstance(value, dict) or not isinstance(value.get("Package"), str) or not value["Package"].strip():
                        raise ValueError
                    cost = end * 4 + 1024
                    self.count += 1
                    if self.memory + cost <= MAX_MEMORY and len(self.packages) == self.count - 1:
                        self.packages.append(value)
                        self.memory += cost
                    self.state = "item_end"
                self.buffer = self.buffer[end:]
            else:
                closing = "]" if self.state == "item_end" else "}"
                if char == closing:
                    self.state = "member_end" if closing == "]" else "done"
                elif char == ",":
                    self.state = "next_item" if self.state == "item_end" else "next_key"
                else:
                    raise ValueError
                self.buffer = self.buffer[1:]


async def read_packages(response, *, max_item_bytes: int) -> PackageList:
    parser = _Parser(max_item_bytes)
    decoder = codecs.getincrementaldecoder("utf-8")()
    received = 0
    try:
        async with asyncio.timeout(READ_SECONDS):
            async for chunk in response.aiter_bytes(chunk_size=65536):
                received += len(chunk)
                if received > MAX_BYTES or not parser.feed(decoder.decode(chunk)):
                    parser.packages.problem = SIZE_LIMIT
                    return parser.packages
            if not parser.feed(decoder.decode(b"", final=True)):
                parser.packages.problem = SIZE_LIMIT
                return parser.packages
    except (TimeoutError, httpx.TimeoutException):
        parser.packages.problem = TIME_LIMIT
        return parser.packages
    if parser.state != "done" or not parser.seen_data:
        raise ValueError
    parser.packages.total = parser.count
    parser.packages.complete = len(parser.packages) == parser.count
    if not parser.packages.complete:
        parser.packages.problem = SIZE_LIMIT
    return parser.packages
