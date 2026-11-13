#!/usr/bin/env python
# coding:utf-8
# Contributor:
#      fffonion        <fffonion@gmail.com>

import re
import time
from typing import Callable

import requests
from .const import *

SOCKS_PROXY_RE = re.compile(r"socks[45][ah]*://([^:^/]+)(\:\d{1,5})*/*$")
HTTP_PROXY_RE = re.compile(r"https*://([^:^/]+)(\:\d{1,5})*/*$")


class ProxyException(Exception):
    def __init__(self, message, retry_after=0.0):
        Exception.__init__(self, message)
        wait_for = 0.0 if retry_after is None else max(0.0, float(retry_after))
        self.retry_after = wait_for
        self.wait_for = wait_for


class ProxyCoolingDown(ProxyException):
    def __init__(self, message="proxy is cooling down", retry_after=0.0):
        ProxyException.__init__(self, message, retry_after=retry_after)


class Proxy(object):
    """The single proxy configured for the application.

    There is no pool to rotate through: either one address is configured or
    all requests go direct.  A temporary site ban puts this proxy on cooldown
    so callers can wait (or fail fast) until the ban expires.
    """

    def __init__(self, logger, addr: str):
        addr = (addr or "").strip()
        if not addr:
            raise ValueError("proxy address is empty")

        if SOCKS_PROXY_RE.match(addr):
            handle = socks_proxy(addr)
        elif HTTP_PROXY_RE.match(addr):
            handle = http_proxy(addr)
        else:
            raise ValueError("%s is not an acceptable proxy address" % addr)

        self.addr = addr
        self.logger = logger
        self.handle: Callable[
            [requests.Session], Callable[..., requests.Response]
        ] = handle
        self.cooldown_until = 0.0

    @property
    def available(self) -> bool:
        return time.time() >= self.cooldown_until

    def next_available_after(self) -> float:
        return max(0.0, self.cooldown_until - time.time())

    def cooldown(self, seconds: float) -> None:
        seconds = max(0.0, float(seconds))
        self.cooldown_until = max(self.cooldown_until, time.time() + seconds)

    def proxied_request(self, session: requests.Session, wait=True):
        if not self.available:
            wait_for = self.next_available_after()
            if not wait:
                raise ProxyCoolingDown(
                    "proxy %s is cooling down for another %.0fs"
                    % (self.addr, wait_for),
                    retry_after=wait_for,
                )
            self.logger.info(
                "proxy %s is cooling down, wait for %.0fs" % (self.addr, wait_for)
            )
            time.sleep(wait_for)
        return self.handle(session)


def socks_proxy(addr):
    proxy_info = {"http": addr, "https": addr}

    def handle(session: requests.Session):
        def f(*args, **kwargs):
            kwargs.update({"proxies": proxy_info})
            return session.request(*args, **kwargs)

        return f

    return handle


def http_proxy(addr):
    proxy_info = {"http": addr, "https": addr}

    def handle(session: requests.Session):
        def f(*args, **kwargs):
            kwargs.update({"proxies": proxy_info})
            return session.request(*args, **kwargs)

        return f

    return handle
