#!/usr/bin/env python
# coding:utf-8
# Contributor:
#      fffonion        <fffonion@gmail.com>

import os
import re
import sys
import uuid
import random
import html
from datetime import datetime, timezone

from ..const import *

if os.name == 'nt':
    filename_filter = re.compile(r"[|:?\\/*'\"<>]")
else:# assume posix
    filename_filter = re.compile(r"[\/:]")

unichr = chr

def parse_cookie(coostr):
    ret = {}
    for coo in coostr.split(";"):
        coo = coo.strip()
        if coo.lower() in ('secure', 'httponly'):
            continue
        _ = coo.split("=")
        k = _[0]
        v = "=".join(_[1:])
        if k.lower() in ('path', 'expires', 'domain', 'max-age', 'comment'):
            continue
        ret[k] = v
    return ret

def make_cookie(coodict):
    return ";".join(map("=".join, coodict.items()))

def make_ua():
    rrange = lambda a, b, c = 1: c == 1 and random.randrange(a, b) or int(1.0 * random.randrange(a * c, b * c) / c)
    ua = 'Mozilla/%d.0 (Windows NT %d.%d) AppleWebKit/%d (KHTML, like Gecko) Chrome/%d.%d Safari/%d' % (
        rrange(4, 7, 10), rrange(5, 7), rrange(0, 3), rrange(535, 538, 10),
        rrange(21, 27, 10), rrange(0, 9999, 10), rrange(535, 538, 10)
    )
    return ua

def get_proxy_policy(cfg):
    mode = str(cfg.get('proxy_mode', 'both') or 'both').lower()
    if mode == 'image':
        return RE_URL_IMAGE
    if mode == 'page':
        return RE_URL_WEBPAGE
    return RE_URL_ALL

def parse_human_time(s):
    rt = 0
    day = re.findall(r'(\d+)\sdays*', s)
    if day:
        rt += 86400 * int(day[0])
    hour = re.findall(r'(\d+)\shours*', s)
    if hour:
        rt += 3600 * int(hour[0])
    minute = re.findall(r'(\d+)\sminutes*', s)
    if minute:
        rt += 60 * int(minute[0])
    else:
        rt += 60
    return rt

# Default pause when the ban page does not expose a usable expiry time.
IP_BAN_FALLBACK_SECONDS = 24 * 60 * 60


def ban_detail_from_text(text):
    """Extract the free-form expiry part of an E-Hentai IP-ban page."""
    if not text:
        return None
    match = re.search(r'The ban expires in (.+?)(?:<|$)', text, re.S)
    return match.group(1).strip() if match else None


def parse_ban_seconds(reason, default=IP_BAN_FALLBACK_SECONDS):
    """Convert an IP-ban expiry description into seconds.

    The site usually says something like "1 hour and 30 minutes". If no
    complete time unit can be found, fall back to 24 hours as required for
    bans that do not disclose an expiry.
    """
    if not reason:
        return default

    total = 0
    matched = False
    for pattern, multiplier in (
        (r'(\d+)\s*days?', 86400),
        (r'(\d+)\s*hours?', 3600),
        (r'(\d+)\s*minutes?', 60),
        (r'(\d+)\s*seconds?', 1),
    ):
        match = re.search(pattern, reason, re.I)
        if not match:
            continue
        total += int(match.group(1)) * multiplier
        matched = True

    return total if matched and total > 0 else default

def parse_gallery_datetime(value):
    """Parse the site's ``Posted`` timestamp as a UTC-aware datetime."""
    if isinstance(value, datetime):
        parsed = value
    else:
        if value is None:
            return None
        text = str(value).strip()
        if not text:
            return None

        parsed = None
        for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
            try:
                parsed = datetime.strptime(text, fmt)
                break
            except ValueError:
                continue
        if parsed is None:
            try:
                parsed = datetime.fromisoformat(text)
            except ValueError:
                return None

    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def htmlunescape(s:str) -> str:
    return html.unescape(s)

def legalpath(s:str) -> str:
    ret = filename_filter.sub(lambda x:"", s)
    if ret.endswith(".") or ret.endswith(" "):
        ret = ret[:-1] + "_"
    return ret
