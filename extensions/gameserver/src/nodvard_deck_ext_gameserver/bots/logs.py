"""Live-Log eines Bots: lesender Strom mit Schwärzung und festen Grenzen."""
from __future__ import annotations

import asyncio
import base64
import codecs
import json
import re
import time
from bisect import bisect_left
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Iterator
from dataclasses import dataclass
from itertools import combinations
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
_MAX_AMBIGUOUS_CSI = 4
_CSI_START = r"(?:\x1b\[|\x9b)"
_CSI_PREFIX = r"[\x30-\x3f]*[\x20-\x2f]*"
_LOG_C1_PREFIX = r"[\x21-\x3f][\x30-\x3f]*[\x21-\x2f]*"
_CSI_FINAL = r"[\x40-\x7e]"
_CSI_BODY = _CSI_PREFIX + _CSI_FINAL
_C1_BYTES = {0xDC00 + code: code for code in range(0x80, 0xA0)}
_CONTROL_CHARS = "".join(map(chr, (
    *range(0x00, 0x09), *range(0x0A, 0x20), *range(0x7F, 0xA0), *range(0x200B, 0x2010),
))) + "\u00ad\u2060\ufeff"
_CONTROL_CHAR = "[" + re.escape(_CONTROL_CHARS) + "]"
_CONTROL_RE = re.compile(_CSI_START + _CSI_BODY + r"|\ufffd|" + _CONTROL_CHAR)
_CSI_TAIL_RE = re.compile(rf"(?:{_CSI_START}{_CSI_PREFIX}|\x9b{_LOG_C1_PREFIX})\Z")
_NOISE = _CONTROL_CHARS + "\ufffd"
_DROP_NOISE = str.maketrans("", "", _NOISE)
_LOG_CONTROL_RE = re.compile(
    r"\x1b\[" + _CSI_BODY
    + rf"|\x9b(?:{_LOG_C1_PREFIX}{_CSI_FINAL}|(?P<short>[HJKm]))"
    + r"|" + _CONTROL_CHAR
)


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


def _csi_runs(raw: str) -> Iterator[tuple[int, int]]:
    """Erkennt auch unterbrochene CSI-Folgen, ohne bei jedem C1 den Rest erneut zu lesen."""
    start = esc = c1 = None
    intermediate = False
    for pos, char in enumerate(raw):
        if char in _NOISE:
            if char == "\x1b" and esc is None:
                esc = pos
            elif char == "\x9b":
                c1 = pos
            continue

        # ESC und Klammer beginnen auch innerhalb eines offenen CSI eine neue Folge.
        if char == "[" and esc is not None:
            start = esc
            intermediate = False
            esc = c1 = None
            continue

        parameter = "0" <= char <= "?"
        if start is None or (intermediate and parameter):
            # Nach einem Zwischenbyte darf nur ein neuer CSI wieder Parameter haben.
            start = c1
            intermediate = False
        esc = c1 = None
        if start is None or parameter:
            continue
        if " " <= char <= "/":
            intermediate = True
            continue
        if "@" <= char <= "~":
            yield start, pos + 1
        start = None
    if start is not None:
        yield start, len(raw)
    elif c1 is not None:
        yield c1, len(raw)


def _clean_line(raw: str, *, complete: bool) -> tuple[str, set[int]]:
    """Merkt zusammengesetzte ESC-Folgen, deren Klammer zum Geheimwert gehören könnte."""
    joined: set[int] = set()
    if "\x1b" in raw or "\x9b" in raw:
        parts: list[str] = []
        pos = length = 0
        for start, stop in _csi_runs(raw):
            before = raw[pos:start].replace("\r", "")
            run = raw[start] + raw[start + 1:stop].translate(_DROP_NOISE)
            if raw[start] == "\x1b" and len(run) < stop - start:
                joined.add(length + len(before))
            parts.extend((before, run))
            length += len(before) + len(run)
            pos = stop
        parts.append(raw[pos:].replace("\r", ""))
        raw = "".join(parts)
    else:
        raw = raw.replace("\r", "")
    if not complete:
        raw = _CSI_TAIL_RE.sub("", raw.rstrip(_CONTROL_CHARS))
    return raw, joined


def _log_controls(raw: str, *, suffix: str = "") -> Iterator[tuple[int, int]]:
    """Lässt bei mehrdeutigem Kurz-CSI den Anfang eines sichtbaren Wortes stehen."""
    pos = 0
    previous = ""
    for match in _LOG_CONTROL_RE.finditer(raw):
        start, stop = match.span()
        if start > pos:
            previous = raw[start - 1]
        if match["short"] and not (previous.isalnum() or previous == "_"):
            following = raw[stop:stop + 1] or suffix
            if following.isalnum() or following == "_":
                stop -= 1
        yield start, stop
        pos = stop


def _log_view(raw: str, controls: Iterable[tuple[int, int]]) -> tuple[str, list[int]]:
    """Entfernt Steuerzeichen und merkt die ursprünglichen Positionen."""
    parts: list[str] = []
    positions: list[int] = []
    pos = 0
    for start, stop in controls:
        parts.append(raw[pos:start])
        positions.extend(range(pos, start))
        pos = stop
    parts.append(raw[pos:])
    positions.extend(range(pos, len(raw)))
    return "".join(parts), positions


class Redactor:
    """Ersetzt bekannte Geheimwerte, auch in anderer Groß- und Kleinschreibung oder kodiert."""

    def __init__(self, values: list[str]) -> None:
        usable = sorted({v for v in values if len(v) >= MIN_SECRET_LEN}, key=lambda v: (-len(v), v))[:MAX_SECRETS]
        self.count = len(usable)
        patterns = {_lower(form) for value in usable for form in _variants(value)}
        for value in usable:
            raw, _ = _clean_line(value, complete=True)
            visible, _ = _log_view(raw, _log_controls(raw))
            patterns.update(_lower(form) for form in (visible, _CONTROL_RE.sub("", raw)) if form)
            if raw[-2:-1] == "\x9b":
                # Direkt vor einem Wort kann der letzte Buchstabe sichtbar bleiben.
                literal, _ = _log_view(raw, _log_controls(raw, suffix="a"))
                if literal:
                    patterns.add(_lower(literal))
        self._patterns = sorted(patterns, key=lambda p: (-len(p), p))
        self.longest = len(self._patterns[0]) if self._patterns else 0

    def _spans(self, text: str, end: int) -> Iterator[tuple[int, int]]:
        """Findet Geheimwerte, die vor `end` anfangen."""
        low = _lower(text)
        for pattern in self._patterns:
            at = low.find(pattern)
            while 0 <= at < end:
                yield at, at + len(pattern)
                at = low.find(pattern, at + 1)

    def redact(self, text: str, limit: int | None = None, *, extra_spans: Iterable[tuple[int, int]] = ()) -> str:
        """Schwärzt `text` und kürzt ihn bei `limit`."""
        end = len(text) if limit is None else max(0, min(limit, len(text)))
        found = list(extra_spans)
        found.extend(self._spans(text, end))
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
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="surrogateescape")
        self._buffer = ""
        self._skipping = False

    def _decode(self, chunk: bytes, *, final: bool = False) -> str:
        # Gültiges UTF-8 hat Vorrang. Einzelne C1-Bytes bleiben für die Bereinigung erhalten.
        text = self._decoder.decode(chunk, final=final).translate(_C1_BYTES)
        return text.encode("utf-8", "surrogateescape").decode("utf-8", "replace")

    def feed(self, chunk: bytes) -> list[str]:
        return [self.render(line) for line in self.split(chunk)]

    def split(self, chunk: bytes) -> list[tuple[str, bool]]:
        """Fertige Zeilen noch ungeschwärzt, je mit der Angabe, ob die Zeile ganz gelesen ist."""
        self._buffer += self._decode(chunk)
        lines: list[tuple[str, bool]] = []
        while (end := self._buffer.find("\n")) >= 0:
            raw, self._buffer = self._buffer[:end], self._buffer[end + 1:]
            if self._skipping:
                self._skipping = False
            else:
                lines.append((raw, True))
        if self._skipping:
            self._buffer = ""
        elif len(self._buffer) > _RAW_CAP or self._ready_to_cut():
            lines.append((self._buffer, False))
            self._buffer, self._skipping = "", True
        return lines

    def _ready_to_cut(self) -> bool:
        threshold = MAX_LINE + self._redactor.longest
        if len(self._buffer) < threshold:
            return False
        raw, _ = _clean_line(self._buffer, complete=False)
        if len(_CONTROL_RE.sub("", raw)) < threshold:
            return False
        # Manche C1-Folgen sind nur in der Anzeige kürzer als in der Suchfassung.
        return "\x9b" not in raw or len(raw) - sum(stop - start for start, stop in _log_controls(raw)) >= threshold

    def flush(self) -> list[str]:
        return [self.render(line) for line in self.rest()]

    def rest(self) -> list[tuple[str, bool]]:
        rest, self._buffer = self._buffer + self._decode(b"", final=True), ""
        if self._skipping or not rest:
            return []
        return [(rest, True)]

    def render(self, line: tuple[str, bool]) -> str:
        raw, complete = line
        raw, joined = _clean_line(raw, complete=complete)
        visible: list[int] = []
        if joined or "\x9b" in raw or "\ufffd" in raw:
            text, visible = _log_view(raw, _log_controls(raw))
        else:
            text = _LOG_CONTROL_RE.sub("", raw)
        # Eine abgeschnittene Zeile zeigt nur, was sicher vor einem angefangenen Geheimwert liegt.
        limit = min(MAX_LINE, len(text))
        if not complete:
            limit = min(limit, max(0, len(text) - self._redactor.longest + 1))
        rendered = (
            self._redact_csi(raw, text, visible, limit, complete, joined)
            if self._redactor.count and visible and limit else self._redactor.redact(text, limit)
        )
        return rendered + CUT if not complete or len(text) > MAX_LINE else rendered

    def _redact_csi(self, raw: str, text: str, visible: list[int], limit: int, complete: bool, joined: set[int]) -> str:
        controls = [match.span() for match in _CONTROL_RE.finditer(raw)]
        ambiguous = [
            start for start, stop in controls if stop > start + 1 and (raw[start] == "\x9b" or start in joined)
        ]
        # Die Zahl der Lesarten verdoppelt sich mit jeder mehrdeutigen Folge.
        if len(ambiguous) > _MAX_AMBIGUOUS_CSI:
            return MASK
        if not complete:
            _, shortest = _log_view(raw, controls)
            safe = len(shortest) - self._redactor.longest + 1
            if safe <= 0:
                return ""
            limit = min(limit, bisect_left(visible, shortest[safe - 1] + 1))

        raw_limit = visible[limit] if limit < len(visible) else len(raw)
        extra: list[tuple[int, int]] = []
        for count in range(len(ambiguous) + 1):
            for literal in combinations(ambiguous, count):
                alternate, positions = _log_view(
                    raw, ((start, start + 1 if start in literal else stop) for start, stop in controls),
                )
                if positions == visible:
                    continue
                for start, stop in self._redactor._spans(alternate, bisect_left(positions, raw_limit)):
                    first = bisect_left(visible, positions[start])
                    last = bisect_left(visible, positions[stop - 1] + 1)
                    if first < min(last, limit):
                        extra.append((first, last))
        return self._redactor.redact(text, limit, extra_spans=extra)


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
