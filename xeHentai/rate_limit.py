#!/usr/bin/env python
# coding:utf-8
"""Thread-safe pacing shared by all gallery-page requests."""

from __future__ import annotations

import threading
import time


class PageRateLimiter:
    """Reserve request start slots with a global minimum interval.

    Multiple workers can call :meth:`wait` concurrently. Slots are reserved
    while holding a short lock and the actual sleep happens outside it, so
    the lock never covers network I/O.
    """

    def __init__(self, interval: float = 0.0):
        self._interval = max(0.0, float(interval or 0.0))
        self._next_at = 0.0
        self._lock = threading.Lock()

    @property
    def interval(self) -> float:
        with self._lock:
            return self._interval

    def set_interval(self, interval: float) -> None:
        interval = max(0.0, float(interval or 0.0))
        with self._lock:
            self._interval = interval
            if interval <= 0:
                self._next_at = 0.0

    def wait(self) -> None:
        """Block until this caller's reserved request start slot."""
        with self._lock:
            interval = self._interval
            if interval <= 0:
                return
            now = time.monotonic()
            slot = max(now, self._next_at)
            self._next_at = slot + interval

        delay = slot - now
        if delay > 0:
            time.sleep(delay)
