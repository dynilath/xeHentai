#!/usr/bin/env python
# coding:utf-8
# Contributor:
#      fffonion        <fffonion@gmail.com>

from dataclasses import dataclass
from functools import wraps
import re


from xeHentai.request_wrapper import HttpRequestResult
from .util.checkfile import extract_img_url_info
from . import util
from .const import *
from .exceptions import (
    GalleryDetailPageParseException,
    GalleryNotFoundException,
    GalleryRemovedException,
    IPBannedException,
    ImagePageInfoParseException,
    ImagePageInvalidException,
    KeyExpiredException,
    MetaDataParseException,
    QuotaExceededException,
    VisibleOnlyInExhentaiException,
)
from typing import Any, Callable, Concatenate, Dict, List, Optional, ParamSpec, Tuple, TypeVar

SUC = 0
FAIL = 1

P = ParamSpec("P")
R = TypeVar("R")


def login_exhentai(r, suc, fail):
    # input login response
    # add cookies if suc; log error fail
    try:
        coo = r.headers.get("set-cookie")
        cooid = re.findall("ipb_member_id=(.*?);", coo)[0]
        coopw = re.findall("ipb_pass_hash=(.*?);", coo)[0]
    except (IndexError,) as ex:
        errmsg = re.findall('<span class="postcolor">([^<]+)</span>', r.text)
        if errmsg:
            fail(errmsg[0])
        else:
            fail("ex: %s" % ex)
        return FAIL
    else:
        suc({"ipb_member_id": cooid, "ipb_pass_hash": coopw})
        return SUC


def _plain_gdd_text(value: str) -> str:
    """Strip tags/entities from one gallery-details table cell."""
    value = re.sub(r"<[^>]+>", " ", value or "")
    value = util.htmlunescape(value).replace("\xa0", " ")
    return re.sub(r"\s+", " ", value).strip()


def _parse_parent_cell(value: str) -> Optional[dict]:
    """Parse the ``Parent:`` cell into ``{gid, url, sethash?}`` or None."""
    text = _plain_gdd_text(value)
    if not text or text.lower() == "none":
        return None

    parent = {"gid": text}
    href = re.search(r'href="([^"]+)"', value or "", re.IGNORECASE)
    if href:
        url = util.htmlunescape(href.group(1))
        parent["url"] = url
        match = re.search(r"/g/(\d+)/([^/\"?#]+)", url)
        if match:
            parent["gid"] = match.group(1)
            parent["sethash"] = match.group(2)

    return parent if parent.get("gid") else None


def _parse_gdd_fields(text: str) -> Dict[str, Any]:
    """Parse the ``#gdd`` gallery info table into posted/language/parent."""
    fields: Dict[str, Any] = {
        "posted": "",
        "language": "",
        "language_translated": False,
        "parent": None,
    }

    gdd_block = re.search(r'<div id="gdd">(.*?)</div>', text or "", re.DOTALL)
    if not gdd_block:
        return fields

    cells: Dict[str, str] = {}
    for label, value in re.findall(
        r'<td class="gdt1">\s*([^<:]+):\s*</td>\s*<td class="gdt2">(.*?)</td>',
        gdd_block.group(1),
        re.DOTALL,
    ):
        cells[label.strip().rstrip(":")] = value

    fields["posted"] = util.parse_gallery_datetime(
        _plain_gdd_text(cells.get("Posted", ""))
    )

    language_html = cells.get("Language", "")
    fields["language_translated"] = bool(
        re.search(
            r'<span[^>]*\bhalp\b[^>]*>\s*TR\s*</span>',
            language_html,
            re.IGNORECASE,
        )
    )
    language_html = re.sub(
        r'<span[^>]*\bhalp\b[^>]*>.*?</span>',
        "",
        language_html,
        flags=re.DOTALL | re.IGNORECASE,
    )
    fields["language"] = _plain_gdd_text(language_html)
    fields["parent"] = _parse_parent_cell(cells.get("Parent", ""))
    return fields


def _parse_category(text: str) -> str:
    """Parse the gallery category shown in the ``#gdc`` block."""
    match = re.search(
        r'<div id="gdc">.*?<div[^>]*>(.*?)</div>',
        text or "",
        re.DOTALL | re.IGNORECASE,
    )
    if not match:
        return ""
    return _plain_gdd_text(match.group(1))


def _parse_rating_fields(text: str) -> Dict[str, Any]:
    """Parse the gallery rating block into count and average."""
    count = 0
    count_match = re.search(r'id="rating_count"[^>]*>\s*([\d,]+)', text or "")
    if count_match:
        try:
            count = int(count_match.group(1).replace(",", ""))
        except ValueError:
            count = 0

    average: Optional[float] = None
    avg_match = re.search(
        r'id="rating_label"[^>]*>\s*Average:\s*([\d.]+)',
        text or "",
        re.IGNORECASE,
    )
    if avg_match:
        try:
            average = float(avg_match.group(1))
        except ValueError:
            average = None

    return {"rating_count": count, "rating_average": average}


def flt_metadata(r: HttpRequestResult) -> Dict[str, Any]:
    # input index response
    # add gallery meta if suc; return errorcode if fail
    if r.response.status_code == 404:
        raise GalleryRemovedException(r.final_url)
    if re.match("Gallery not found", r.response.text):
        raise GalleryNotFoundException(r.final_url)
    if re.match("This gallery is pining for the fjords", r.response.text):
        raise VisibleOnlyInExhentaiException(r.final_url)
    elif re.match("This IP address has been temporarily banned", r.response.text):
        raise IPBannedException(
            r.final_url, util.ban_detail_from_text(r.response.text)
        )

    meta = {}

    try:
        title_japanese = util.htmlunescape(
            re.findall(r'="gj">(.*?)<\/h1>', r.response.text)[0]
        )
        title_primary = util.htmlunescape(
            re.findall(r'="gn">(.*?)<\/h1>', r.response.text)[0]
        )

        # preferred readable naming
        meta["title_japanese"] = title_japanese
        meta["title_primary"] = title_primary

        # backward-compatible aliases
        meta["gjname"] = title_japanese
        meta["gnname"] = title_primary
        # don't assign title now, select by cfg['jpn_title']
        meta["total"] = int(
            re.findall('Length:</td><td class="gdt2">(\\d+)\\s+page', r.response.text)[
                0
            ]
        )
        meta["finished"] = 0
        meta["tags"] = re.findall("toggle_tagmenu\\([^)']+'([^']+)'", r.response.text)
        meta["category"] = _parse_category(r.response.text)
        meta.update(_parse_gdd_fields(r.response.text))
        meta.update(_parse_rating_fields(r.response.text))
        meta["metaVersion"] = CURRENT_META_VERSION

        # TODO: parse cookie to calc thumbnail_cnt (tr_2, ts_m)
        _ = re.findall(
            "Showing (\\d+) \\- (\\d+) of ([\\d,]+) images", r.response.text
        )[0]
        meta["thumbnail_cnt"] = int(_[1]) - int(_[0]) + 1

        meta["newer_versions"] = []
        gnd_block = re.search(r'<div id="gnd">(.+?)<\/div>', r.response.text, re.DOTALL)
        if gnd_block:
            for _u, _gid, _sethash, _title, _added in re.findall(
                r'<a href="(https?:\/\/(?:e-|ex)hentai\.org\/g\/(\d+)\/([^\/"]+)\/?)">([^<]+)<\/a>,\s*added\s*([^<]+)',
                gnd_block.group(1),
            ):
                meta["newer_versions"].append(
                    {
                        "url": util.htmlunescape(_u),
                        "gid": str(_gid),
                        "sethash": str(_sethash),
                        "title": util.htmlunescape(_title),
                        "added": _added.strip(),
                    }
                )
            
        return meta
    except Exception as e:
        raise MetaDataParseException(
            r.final_url, "can't parse gallery metadata: %s" % e
        ) from e


def flt_pageurl(r: HttpRequestResult) -> List[Tuple[str, str, str]]:
    if re.match("This IP address has been temporarily banned", r.response.text):
        raise IPBannedException(
            r.final_url, util.ban_detail_from_text(r.response.text)
        )
    # input gallery response
    # result[0]: page url;
    # result[1]: page id;
    # result[2]: original file name (may be empty)
    picpage: list[tuple[str, str, str]] = re.findall(
        '<a href="(%s\\/.\\/[a-f0-9]{10}\\/\\d+\\-\\d+)"><div title="Page (\\d+): ([^"]*)"'
        % RESTR_SITE,
        r.response.text,
    )
    # (page url, page id, original file name)
    if not picpage:
        raise GalleryDetailPageParseException(
            r.final_url, "can't find image page urls in gallery page"
        )
    return picpage

def flt_quota_check(func: Callable[Concatenate[HttpRequestResult, P], R]):
    @wraps(func)
    def _(r: HttpRequestResult, *args: P.args, **kwargs: P.kwargs) -> R:
        content_type = r.response.headers.get("content-type", "")
        if r.response.status_code == 403:
            raise KeyExpiredException(r.final_url)
        elif r.response.status_code == 509:
            raise QuotaExceededException(
                r.final_url, "HTTP 509 bandwidth limit exceeded"
            )
        elif r.content_length in [925, 144, 210, 1009]:
            raise QuotaExceededException(
                r.final_url,
                f"quota page content-length fingerprint ({r.content_length} bytes)",
            )
        elif QUOTA_509_GIF_FRAGMENT in r.final_url:
            raise QuotaExceededException(
                r.final_url, "509.gif detected in response URL"
            )
        elif (
            r.content_length < 200
            and content_type.startswith("text")
            and re.search("exceeded your image viewing limits", r.response.text)
        ):
            raise QuotaExceededException(
                r.final_url, "image viewing limits exceeded (text match)"
            )
        else:
            return func(r, *args, **kwargs)

    return _

@dataclass
class ImgUrlFilterResult:
    # unpad_fid, file_hash, file_ext, img_url, reload_url
    unpad_fid: str
    file_hash: str
    file_ext: str
    img_url: str
    reload_url: str


@flt_quota_check
def flt_imgurl_wrapper(r: HttpRequestResult, ori: bool):
    # input per image page response
    # add (image url, reload url, filename) to queue if suc
    # return (errorcode, page_url) if fail
    if re.match("Invalid page", r.response.text):
        raise ImagePageInvalidException(r.final_url)

    _ = re.findall(r'src="([^"]+keystamp[^"]+)"', r.response.text)
    if not _:
        _ = re.findall(r'src="([^"]+)"\s+style="', r.response.text)
    if not _:
        raise ImagePageInfoParseException(
            r.final_url, "can't find image url in page"
        )
    page_img_url = util.htmlunescape(_[0])

    page_img_url_info = extract_img_url_info(page_img_url)
    if not page_img_url_info:
        raise ImagePageInfoParseException(r.final_url, "can't parse image url info")

    _ = re.findall(r"<\/a><\/div><div>(.*?) :: ?\d+ x \d+[ <]", r.response.text)
    if not _:
        raise ImagePageInfoParseException(
            r.final_url, "can't find original_file_name in page"
        )
    original_file_name = _[0].strip()

    if "image.php" in original_file_name:
        raise ImagePageInfoParseException(
            r.final_url, "filename is image.php, can't parse original filename"
        )

    _ = re.findall(r"\/(\w+)\/(\d+)-(\d*)", r.final_url)
    if not _:
        raise ImagePageInfoParseException(
            r.final_url, "can't parse page id from url"
        )
    orignal_hash, gid, unpad_fid = _[0]

    # original url example: https://exhentai.org/fullimg/92997/9/77hogvralgb/009.jpg

    original_img_url = re.findall(
        r'class="mr".+<a href="(.+)"\s*>Download original', r.response.text
    )
    original_img_url = (
        util.htmlunescape(original_img_url[0]) if original_img_url else page_img_url
    )
    original_file_name = os.path.basename(original_img_url)
    original_ext = os.path.splitext(original_file_name)[1]

    _ = re.findall(r"return nl\('([a-zA-Z\d\-]+)'\)", r.response.text)
    if not _:
        raise ImagePageInfoParseException(
            r.final_url, "can't find js nl value in page"
        )
    js_nl = _[0]

    reload_url = "%s%snl=%s" % (
        r.final_url,
        "&" if "?" in r.final_url else "?",
        js_nl,
    )

    img_url = original_img_url if ori else page_img_url
    file_hash = orignal_hash if ori else page_img_url_info.sha1[:10]
    file_ext = original_ext if ori else page_img_url_info.format

    return ImgUrlFilterResult(unpad_fid, file_hash, file_ext, img_url, reload_url)
