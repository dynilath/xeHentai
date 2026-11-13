from dataclasses import dataclass

import requests
from . import util
from .const import DEFAULT_MAX_REDIRECTS, QUOTA_509_GIF_FRAGMENT
from .exceptions import (
    IPBannedException,
    LoginRequiredException,
    RequestInvalidURLException,
    RequestRetryExhaustedException,
)
from .i18n import i18n
from .proxy import Proxy, ProxyCoolingDown
from .util.logger import Logger

import random
import re
import time
import urllib3
from typing import Callable, Dict, Optional

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
if urllib3.util.ssl_ and hasattr(urllib3.util.ssl_, "DEFAULT_CIPHERS"):  # type: ignore
    urllib3.util.ssl_.DEFAULT_CIPHERS += ":HIGH:!DH:!aNULL"  # type: ignore


def _is_509gif(content: str) -> bool:
    return content.find(QUOTA_509_GIF_FRAGMENT) != -1


def _is_retryable_request_exception(ex: Exception) -> bool:
    # Treat low-level transport/handshake failures as transient and retryable.
    return isinstance(
        ex,
        (
            requests.exceptions.ProxyError,
            requests.exceptions.Timeout,
            requests.exceptions.SSLError,
            requests.exceptions.ConnectionError,
            requests.exceptions.ChunkedEncodingError,
            requests.exceptions.ContentDecodingError,
        ),
    )


def _is_retryable_status_code(status_code: int) -> bool:
    RETRY_STATUS_CODES = {
        408,
        429,
        500,
        502,
        503,
        504,
        520,
        522,
        524,
    }
    return status_code in RETRY_STATUS_CODES


@dataclass
class HttpRequestResult:
    response: requests.Response
    content_length: int
    final_url: str


class HttpRequest(object):
    def __init__(
        self, headers: Dict[str, str], logger: Logger, logger_prefix: str = "main"
    ):
        self.session = requests.Session()
        self.session.headers.update(headers)
        self.logger = logger
        self.logger_prefix = logger_prefix

    def request(
        self,
        method,
        url,
        data=None,
        stream=False,
        retry=2,
        timeout=10,
        proxy: Optional[Proxy] = None,
        proxy_wait=False,
        logger: Optional[Logger] = None,
        logger_prefix=None,
    ):
        logger = self.logger if logger is None else logger
        logger_prefix = self.logger_prefix if logger_prefix is None else logger_prefix
        retry_count = 0
        url_history = [url]
        last_ex = None

        r: Optional[requests.Response] = None
        content_length: Optional[int] = None
        final_url: Optional[str] = None

        while retry_count < retry:
            current_url = url_history[-1]

            if not current_url:
                raise RequestInvalidURLException(url=current_url)

            try:
                if proxy:
                    f: Callable[..., requests.Response] = proxy.proxied_request(
                        self.session, wait=proxy_wait
                    )
                else:
                    f = self.session.request

                r = f(
                    method,
                    current_url,
                    allow_redirects=False,
                    data=data,
                    timeout=timeout,
                    stream=stream,
                    verify=False,
                )

                if not stream:
                    content = r.content

            except ProxyCoolingDown as ex:
                last_ex = ex
                logger.debug(
                    "%s %s %s: %s" % (logger_prefix, method, current_url, str(ex))
                )
                time.sleep(random.random() + 0.618)
                retry_count += 1
                continue
            except requests.RequestException as ex:
                logger.debug(
                    "%s %s %s: %s" % (logger_prefix, method, current_url, str(ex))
                )
                if _is_retryable_request_exception(ex):
                    last_ex = ex
                    time.sleep(random.random() + 0.618)
                    retry_count += 1
                    continue

                # Non-transport request exceptions should exit immediately.
                raise

            _content_length = r.headers.get("content-length")
            if _content_length is not None:
                content_length = int(_content_length)
            elif not stream:
                content_length = len(r.content)
            else:
                content_length = 0

            logger.debug(
                "%s %s %s %d %d"
                % (logger_prefix, method, current_url, r.status_code, content_length)
            )

            if 300 < r.status_code < 400:
                _new_url = r.headers.get("location")
                if _new_url:
                    url_history.append(_new_url)
                    if len(url_history) > DEFAULT_MAX_REDIRECTS:
                        raise requests.TooManyRedirects(
                            "too many redirects: %s" % url_history[0]
                        )
                    continue

            if _is_retryable_status_code(r.status_code):
                retry_count += 1
                continue

            # HTTP 200 with an empty HTML body means the site returned a
            # login-required page (cookies expired): fail immediately, retry is pointless.
            if (
                r.status_code == 200
                and content_length == 0
                and "text/html" in r.headers.get("content-type", "").lower()
            ):
                raise LoginRequiredException(url=current_url)

            if content_length < 1024 and re.search(
                r"IP address has been temporarily banned", r.text
            ):
                detail = util.ban_detail_from_text(r.text)
                retry_after = util.parse_ban_seconds(detail)
                if proxy is not None:
                    logger.info(i18n.PROXY_COOLING_DOWN % retry_after)
                    proxy.cooldown(seconds=retry_after)
                raise IPBannedException(current_url, detail)

            if proxy is not None:
                if content_length < 1024 and _is_509gif(r.text):
                    proxy.cooldown(seconds=3600)
                    retry_count += 1
                    continue
                elif content_length == 0 and r.status_code == 200:
                    retry_count += 1
                    continue

            r.encoding = "utf-8"
            final_url = r.url
            return HttpRequestResult(
                response=r, content_length=content_length, final_url=final_url
            )

        raise RequestRetryExhaustedException(
            url=url_history[0], retry=retry, last_ex=last_ex
        ) from last_ex
