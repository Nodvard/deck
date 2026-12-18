"""Mengenbegrenzung für teure oder sensible Aktionen: höchstens `limit` Aufrufe je Schlüssel im gleitenden Zeitfenster
(nur im Prozessspeicher, synchron und ohne `await`)."""

from __future__ import annotations

import math
import threading
import time
import weakref
from collections import deque

_SWEEP_THRESHOLD = 1024
_windows: weakref.WeakSet[SlidingWindow] = weakref.WeakSet()


def _now() -> float:
    return time.monotonic()


class SlidingWindow:
    def __init__(self, limit: int, window_s: int) -> None:
        self.limit = limit
        self.window_s = window_s
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()
        _windows.add(self)

    def hit(self, key: str) -> int:
        """Zählt einen Aufruf: `0` heißt erlaubt, sonst die Wartezeit in Sekunden (abgelehnte Aufrufe zählen nicht)."""
        with self._lock:
            now = _now()
            cutoff = now - self.window_s
            hits = self._active_hits(key, cutoff)
            if hits is not None and len(hits) >= self.limit:
                return max(1, math.ceil(hits[0] + self.window_s - now))
            if hits is None:
                hits = self._hits[key] = deque()
            hits.append(now)
            if len(self._hits) > _SWEEP_THRESHOLD:
                self._sweep(cutoff)
            return 0

    def wait(self, key: str) -> int:
        """Wie `hit`, zählt aber nicht: `0` heißt, ein weiterer Aufruf wäre erlaubt, sonst die Wartezeit in Sekunden."""
        with self._lock:
            now = _now()
            cutoff = now - self.window_s
            hits = self._active_hits(key, cutoff)
            if hits is not None and len(hits) >= self.limit:
                return max(1, math.ceil(hits[0] + self.window_s - now))
            return 0

    def remaining(self, key: str) -> int:
        """Freie Aufrufe im aktuellen Zeitfenster, ohne selbst einen zu zählen."""
        with self._lock:
            hits = self._active_hits(key, _now() - self.window_s)
            return self.limit - len(hits or ())

    def _active_hits(self, key: str, cutoff: float) -> deque[float] | None:
        hits = self._hits.get(key)
        if hits is not None:
            while hits and hits[0] <= cutoff:
                hits.popleft()
            if not hits:
                del self._hits[key]
                return None
        return hits

    def _sweep(self, cutoff: float) -> None:
        for key, hits in list(self._hits.items()):
            while hits and hits[0] <= cutoff:
                hits.popleft()
            if not hits:
                del self._hits[key]

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


def reset_all() -> None:
    """Vergisst alle Zähler aller Fenster (für Tests)."""
    for window in list(_windows):
        window.reset()


def wait_text(seconds: int) -> str:
    minutes = max(1, math.ceil(seconds / 60))
    return f"{minutes} {'Minute' if minutes == 1 else 'Minuten'}"
