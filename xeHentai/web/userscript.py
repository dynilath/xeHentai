"""Userscript serve endpoint — serves xeh_batch.user.js with BASE_URL auto-configured."""

import re
from functools import lru_cache
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import Response

router = APIRouter(tags=["userscript"])

# The userscript lives in a sibling .js file; __BASE_URL__ is replaced at serve time.
_SCRIPT_PATH = Path(__file__).resolve().parent / "xeh_batch.user.js"

# The base URL ends up inside a JS string literal, so only characters that can
# appear in a scheme://host[:port] origin are accepted.
_NETLOC_RE = re.compile(r"^[A-Za-z0-9.\-\[\]:]+$")


@lru_cache(maxsize=1)
def _read_userscript_template() -> str:
    """Read the userscript template from disk (cached after first read)."""
    return _SCRIPT_PATH.read_text(encoding="utf-8")


def _normalize_base(value: Optional[str]) -> Optional[str]:
    """Return *value* as a safe ``scheme://host[:port]`` origin, or None.

    Paths, queries, fragments, credentials and any character that could break
    out of the JS string literal (quotes, backslashes, whitespace) are rejected."""
    value = (value or "").strip()
    if not value:
        return None
    parsed = urlparse(value)
    if parsed.scheme not in ("http", "https"):
        return None
    if not parsed.netloc or not _NETLOC_RE.match(parsed.netloc):
        return None
    if parsed.path not in ("", "/") or parsed.params or parsed.query or parsed.fragment:
        return None
    return "%s://%s" % (parsed.scheme, parsed.netloc)


def _build_base_url(request: Request) -> str:
    """Derive the server's base URL from the incoming request.

    Uses the Host header when available, falling back to the configured
    webui_host:webui_port from xeH config. This only ever sees the internal
    address, so behind a reverse proxy the web UI passes ``?base=`` instead."""
    xeH = request.app.state.xeH
    host = request.headers.get("host", "")
    if host:
        scheme = "https" if request.url.scheme == "https" else "http"
        normalized = _normalize_base("%s://%s" % (scheme, host))
        if normalized:
            return normalized
    # Fallback to configured address
    cfg_host = xeH.config.get("webui_host", "localhost")
    cfg_port = xeH.config.get("webui_port") or 8010
    normalized = _normalize_base("http://%s:%s" % (cfg_host, cfg_port))
    return normalized or "http://localhost:8010"


@router.get("/userscript/xeh_batch.user.js", response_class=Response)
async def serve_userscript(
    request: Request,
    base: Optional[str] = Query(
        None,
        description="Origin the browser reached this server on, e.g. https://xeh.example.com",
    ),
):
    """Serve the userscript with BASE_URL set to this server's address.

    The web UI passes ``?base=<window.location.origin>`` so deployments behind a
    reverse proxy bake in the public scheme and host instead of the internal
    address visible to this process."""
    if base:
        base_url = _normalize_base(base)
        if base_url is None:
            raise HTTPException(status_code=400, detail="Invalid base URL")
    else:
        base_url = _build_base_url(request)
    content = _read_userscript_template().replace("__BASE_URL__", base_url)
    return Response(
        content=content,
        media_type="application/javascript; charset=utf-8",
    )
