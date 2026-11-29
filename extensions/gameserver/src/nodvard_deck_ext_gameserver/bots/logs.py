"""Live-Log eines Bots: lesender Strom mit Schwärzung und festen Grenzen."""
from __future__ import annotations

import asyncio
import base64
import codecs
import json
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, quote_plus

from . import commands
from .executor import secret_names
from .fingerprint import fingerprint, matches

MASK = "***"
MAX_SECRETS = 50
MIN_SECRET_LEN = 6
MAX_LINE = 4000
MAX_LINES_PER_S = 200
MAX_STREAM_S = 900
RECHECK_S = 5.0
_RAW_CAP = 65536
CUT = " … (Zeile gekürzt)"
MAX_STREAMS_PER_BOT = 3
BUSY = "Am Bot läuft gerade eine Aktion. Öffne den Live-Log gleich noch einmal."
CHANGED = "Die Geheimnisse des Bots wurden geändert. Wähle erst „Anwenden“, dann gibt es wieder einen Live-Log."
# Farbcodes, Steuerzeichen und unsichtbare Zeichen: Sie könnten einen Geheimwert sonst in zwei Hälften teilen.
_CONTROL_RE = re.compile("\x1b\\[[0-?]*[ -/]*[@-~]|[\x00-\x08\x0a-\x1f\x7f-\x9f\u00ad\u200b-\u200f\u2060\ufeff]")


class LogRefused(Exception):
    """Es gibt keinen Live-Log; der Text sagt warum."""


@dataclass(frozen=True)
class Target:
    container_id: str
    user: str
    running: bool


def parse_target(name: str, output: str) -> Target:
    """Wertet `commands.console_target` aus und lehnt jeden Container ab, der nicht zu diesem Bot gehört."""
    lines = output.strip().splitlines()
    parts = lines[0].split("|") if len(lines) == 1 else []
    if len(parts) != 4 or not commands.CONTAINER_ID_RE.match(parts[0]):
        raise LogRefused("Der Container des Bots ließ sich nicht prüfen.")
    if parts[1] != name:
        raise LogRefused("Der Container gehört nicht zu diesem Bot.")
    return Target(parts[0], parts[2], parts[3] == "true")


async def read_target(ctx: Any, host: Any, name: str) -> Target:
    try:
        result = await ctx.exec.run_argv(host, commands.console_target(name), timeout_s=20)
    except Exception:  # noqa: BLE001 - der Grund vom Server gehört nicht in die Antwort
        raise LogRefused("Der Server ist gerade nicht erreichbar.") from None
    if result.exit_code != 0:
        if "no such" in (result.stderr or "").lower():
            raise LogRefused("Container fehlt. Wähle „Reparieren“.")
        raise LogRefused("Der Container des Bots ließ sich nicht prüfen.")
    return parse_target(name, result.stdout)


def _variants(value: str) -> set[str]:
    raw = value.encode()
    forms = {
        value, quote(value, safe=""), quote_plus(value), json.dumps(value)[1:-1],
        json.dumps(value, ensure_ascii=False)[1:-1], raw.hex(),
        base64.b64encode(raw).decode().rstrip("="), base64.urlsafe_b64encode(raw).decode().rstrip("="),
    }
    return {form for form in forms if len(form) >= MIN_SECRET_LEN}


def _lower(text: str) -> str:
    """Kleinschreibung, die jede Stelle an ihrem Platz lässt."""
    low = text.lower()
    return low if len(low) == len(text) else "".join(c.lower() if len(c.lower()) == 1 else c for c in text)


class Redactor:
    """Ersetzt bekannte Geheimwerte, auch in anderer Groß- und Kleinschreibung oder kodiert."""

    def __init__(self, values: list[str]) -> None:
        usable = sorted({v for v in values if len(v) >= MIN_SECRET_LEN}, key=lambda v: (-len(v), v))[:MAX_SECRETS]
        self.count = len(usable)
        self._patterns = sorted({_lower(form) for value in usable for form in _variants(value)}, key=lambda p: (-len(p), p))
        self.longest = len(self._patterns[0]) if self._patterns else 0

    def redact(self, text: str, limit: int | None = None) -> str:
        """Schwärzt `text`; mit `limit` endet die Ausgabe an dieser Stelle des Originals."""
        end = len(text) if limit is None else max(0, min(limit, len(text)))
        low = _lower(text)
        found: list[tuple[int, int]] = []
        for pattern in self._patterns:
            at = low.find(pattern)
            while 0 <= at < end:
                found.append((at, at + len(pattern)))
                at = low.find(pattern, at + 1)
        # Treffer, die sich überlappen, werden ein Block; sonst bliebe vom zweiten ein Rest stehen.
        spans: list[list[int]] = []
        for start, stop in sorted(found):
            if spans and start <= spans[-1][1]:
                spans[-1][1] = max(spans[-1][1], stop)
            else:
                spans.append([start, stop])
        out, pos = [], 0
        for start, stop in spans:
            out += [text[pos:start], MASK]
            pos = stop
        return "".join(out) + text[pos:end]


class LineReader:
    """Setzt gelesene Blöcke zu ganzen Zeilen zusammen; geschwärzt wird erst die ganze Zeile."""

    def __init__(self, redactor: Redactor) -> None:
        self._redactor = redactor
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._buffer = ""
        self._skipping = False

    def feed(self, chunk: bytes) -> list[str]:
        return [self.render(line) for line in self.split(chunk)]

    def split(self, chunk: bytes) -> list[tuple[str, bool]]:
        """Fertige Zeilen noch ungeschwärzt, je mit der Angabe, ob die Zeile ganz gelesen ist."""
        self._buffer += self._decoder.decode(chunk)
        lines: list[tuple[str, bool]] = []
        while (end := self._buffer.find("\n")) >= 0:
            raw, self._buffer = self._buffer[:end], self._buffer[end + 1:]
            if self._skipping:
                self._skipping = False
            else:
                lines.append((_CONTROL_RE.sub("", raw), True))
        if self._skipping:
            self._buffer = ""
        elif self._buffer:
            cleaned = _CONTROL_RE.sub("", self._buffer)
            if len(cleaned) >= MAX_LINE + self._redactor.longest or len(self._buffer) > _RAW_CAP:
                lines.append((cleaned, False))
                self._buffer, self._skipping = "", True
        return lines

    def flush(self) -> list[str]:
        return [self.render(line) for line in self.rest()]

    def rest(self) -> list[tuple[str, bool]]:
        rest, self._buffer = self._buffer + self._decoder.decode(b"", final=True), ""
        if self._skipping or not rest:
            return []
        return [(_CONTROL_RE.sub("", rest), True)]

    def render(self, line: tuple[str, bool]) -> str:
        text, complete = line
        if complete and len(text) <= MAX_LINE:
            return self._redactor.redact(text)
        # Eine abgeschnittene Zeile zeigt nur, was sicher vor einem angefangenen Geheimwert liegt.
        limit = MAX_LINE if complete else min(MAX_LINE, len(text) - self._redactor.longest + 1)
        return self._redactor.redact(text, limit) + CUT


async def read_secrets(ctx: Any, bot: str, entry: dict[str, Any]) -> dict[str, str]:
    """Liest die Geheimwerte des Bots; ohne sie gibt es keinen Log."""
    try:
        values = {}
        for name in secret_names(entry):
            handle = await ctx.secrets.get_handle(f"bot-secret:{bot}:{name}")
            async with ctx.vault_use(handle) as value:
                values[name] = str(value)
    except Exception:  # noqa: BLE001 - ohne jeden Wert wird nichts gezeigt
        raise LogRefused(
            "Die Geheimnisse des Bots ließen sich nicht lesen. Ohne sie zeigt Deck keinen Live-Log, damit nichts offen erscheint."
        ) from None
    return values


async def load_redactor(ctx: Any, bot: str, entry: dict[str, Any]) -> Redactor:
    return Redactor(list((await read_secrets(ctx, bot, entry)).values()))


async def check_applied(ctx: Any, entry: dict[str, Any], values: dict[str, str]) -> str:
    """Lehnt ab, wenn der Container andere Werte kennt als der Tresor, die alten könnte Deck nicht schwärzen; gibt den Abdruck zurück."""
    try:
        current = await fingerprint(ctx, values)
    except Exception:  # noqa: BLE001 - lieber kein Log als ein ungeprüfter
        raise LogRefused("Ob der Bot die aktuellen Geheimnisse kennt, ließ sich nicht prüfen.") from None
    if not matches(entry, current):
        raise LogRefused(CHANGED)
    return current


async def events(
    chunks: AsyncIterator[bytes], redactor: Redactor, check: Callable[[], Awaitable[str | None]], *,
    clock: Callable[[], float] = time.monotonic, recheck_s: float | None = None, max_s: float | None = None,
) -> AsyncIterator[dict[str, str]]:
    """Zeilen als `line`, Hinweise als `note`, am Schluss genau ein `end` mit dem Grund."""
    recheck_s = RECHECK_S if recheck_s is None else recheck_s
    max_s = MAX_STREAM_S if max_s is None else max_s
    reader = LineReader(redactor)
    started = clock()
    next_check = started + recheck_s
    window, sent, dropped = started, 0, 0
    source = chunks.__aiter__()
    pending: asyncio.Future[bytes] | None = None
    try:
        while True:
            now = clock()
            if now - started >= max_s:
                yield {"end": f"Der Live-Log endet nach {round(max_s / 60)} Minuten. Öffne ihn neu, um weiterzulesen."}
                return
            if now >= next_check:
                next_check = now + recheck_s
                if reason := await check():
                    yield {"end": reason}
                    return
            if pending is None:
                pending = asyncio.ensure_future(source.__anext__())
            wait = max(0.0, min(next_check, started + max_s) - clock())
            done, _ = await asyncio.wait({pending}, timeout=wait)
            if not done:
                continue
            task, pending = pending, None
            try:
                lines = reader.split(task.result())
                finished = False
            except StopAsyncIteration:
                lines, finished = reader.rest(), True
            except Exception:  # noqa: BLE001 - der Grund vom Server gehört nicht in den Strom
                yield {"end": "Die Verbindung zum Server ist abgebrochen."}
                return
            for line in lines:
                now = clock()
                if now - window >= 1.0:
                    if dropped:
                        yield {"note": f"{dropped} Zeilen ausgelassen, der Bot schreibt gerade zu schnell."}
                    window, sent, dropped = now, 0, 0
                if sent >= MAX_LINES_PER_S:
                    dropped += 1
                    continue
                sent += 1
                # Geschwärzt wird erst nach der Ratengrenze: Ausgelassene Zeilen kosten so keine Rechenzeit.
                yield {"line": reader.render(line)}
            await asyncio.sleep(0)
            if finished:
                if dropped:
                    yield {"note": f"{dropped} Zeilen ausgelassen, der Bot schreibt gerade zu schnell."}
                yield {"end": "Der Log ist zu Ende: Der Container läuft nicht mehr oder wurde neu angelegt."}
                return
    finally:
        if pending is not None:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)


def encode(event: dict[str, str]) -> bytes:
    return (json.dumps(event, ensure_ascii=False) + "\n").encode()
