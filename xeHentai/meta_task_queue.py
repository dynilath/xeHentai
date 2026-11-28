#!/usr/bin/env python
# coding:utf-8
"""Generic serialized queue for gallery metadata fetches.

Every job is a request for structured gallery metadata:
``GET <gallery URL>`` -> ``filters.flt_metadata`` + ``filters.flt_pageurl``.
Callers receive a :class:`concurrent.futures.Future` and decide whether to
wait for it (task stages) or attach a completion callback (subscriptions).

Jobs are deduplicated by key while queued/running and run one at a time so
subscription checks, task GET_META stages and refetch work all share
the same site pacing and IP-ban gate.
"""

from __future__ import annotations

import queue
import threading
from concurrent.futures import Future, InvalidStateError
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from . import filters
from .exceptions import IPBannedException
from .proxy import ProxyCoolingDown
from .request_wrapper import HttpRequest


@dataclass(frozen=True)
class MetaRequest:
    """Description of one gallery-page metadata fetch."""

    url: str
    retry: int = 3
    timeout: float = 10.0
    use_proxy: bool = True
    # Lower values run first. Task GET_META (0) and manual checks (1) run
    # before periodic subscription checks (10); background bulk refetches use
    # an even lower priority (20) so they cannot starve the scheduler.
    priority: int = 10
    logger_prefix: str = "meta"
    key: Optional[str] = None


@dataclass
class MetaData:
    """Structured result shared by task, subscription and refetch callers."""

    url: str
    meta: Dict[str, Any]
    page_urls: List[Tuple[str, str, str]]


class MetaTaskQueue:
    """Run metadata fetch jobs serially on a daemon worker thread."""

    def __init__(self, host, logger):
        self._host = host
        self._logger = logger
        # (priority, sequence, MetaRequest, Future)
        self._queue: "queue.PriorityQueue[Any]" = queue.PriorityQueue()
        self._futures: Dict[str, Future[MetaData]] = {}
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._sequence = 0

    # ── lifecycle ───────────────────────────────────────────────────────

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop, name="meta-task", daemon=True
        )
        self._thread.start()

    def stop(self, timeout: float = 10.0) -> None:
        self._stop.set()
        # Priority -1 keeps the sentinel ahead of every real job.
        self._queue.put((-1, -1, None, None))
        with self._lock:
            futures = list(self._futures.values())
            self._futures.clear()
        for future in futures:
            future.cancel()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)

    # ── submission ──────────────────────────────────────────────────────

    def fetch(self, request: MetaRequest) -> "Future[MetaData]":
        """Queue *request* and return its structured metadata Future.

        If a job with the same key is already queued or running, its existing
        Future is returned instead of hitting the same page twice.
        """
        key = request.key or request.url
        with self._lock:
            existing = self._futures.get(key)
            if existing is not None:
                return existing
            future: "Future[MetaData]" = Future()
            self._futures[key] = future
            sequence = self._sequence
            self._sequence += 1
        self._queue.put((request.priority, sequence, request, future))
        self.start()
        return future

    def pending(self, key: str) -> bool:
        with self._lock:
            return key in self._futures

    # ── worker ──────────────────────────────────────────────────────────

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                _, _, request, future = self._queue.get(timeout=0.5)
            except queue.Empty:
                continue
            if request is None or future is None:
                break
            if future.cancelled():
                self._forget(request, future)
                continue

            try:
                if not self._wait_for_ban():
                    future.cancel()
                    break
                data = self._read_meta(request)
            except BaseException as ex:
                self._handle_error(request, future, ex)
            else:
                if not future.cancelled():
                    try:
                        future.set_result(data)
                    except InvalidStateError:
                        pass
            finally:
                self._forget(request, future)

    def _read_meta(self, request: MetaRequest) -> MetaData:
        req = HttpRequest(
            self._host.headers,
            self._logger,
            logger_prefix=request.logger_prefix,
        )
        response = req.request(
            "GET",
            request.url,
            retry=request.retry,
            timeout=request.timeout,
            proxy=self._host.proxy if request.use_proxy else None,
            proxy_wait=False,
            page_limiter=getattr(
                getattr(self._host, "_task_control", None), "page_limiter", None
            ),
        )
        meta = filters.flt_metadata(response)
        page_urls = filters.flt_pageurl(response)
        return MetaData(url=request.url, meta=meta, page_urls=page_urls)

    def _wait_for_ban(self) -> bool:
        """Block while the task loop's IP-ban gate is active."""
        task_control = getattr(self._host, "_task_control", None)
        while not self._stop.is_set():
            if task_control is None:
                return True
            remaining = task_control.ip_ban_remaining()
            if remaining <= 0:
                return True
            self._stop.wait(min(remaining, 5.0))
        return False

    def _handle_error(
        self, request: MetaRequest, future: "Future[MetaData]", ex: BaseException
    ) -> None:
        if isinstance(ex, (IPBannedException, ProxyCoolingDown)):
            task_control = getattr(self._host, "_task_control", None)
            if task_control is not None:
                task_control.note_ip_ban(getattr(ex, "retry_after", 0.0))
        if not future.cancelled():
            try:
                future.set_exception(ex)
            except InvalidStateError:
                pass

    def _forget(self, request: MetaRequest, future: "Future[MetaData]") -> None:
        key = request.key or request.url
        with self._lock:
            if self._futures.get(key) is future:
                del self._futures[key]
