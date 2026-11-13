"""Content-addressed image serving and archive download endpoints."""

import os
import zipfile
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, StreamingResponse

router = APIRouter(tags=["media"])

IMMUTABLE_CACHE = "public, max-age=31536000, immutable"

# Read granularity when streaming a member out of an archive. Larger than
# Starlette's 64 KiB FileResponse default so a tens-of-MB page needs far fewer
# reads (each of which crosses the anyio threadpool limiter).
ARCHIVE_CHUNK_SIZE = 512 * 1024
MIME_MAP = {
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "png": "image/png",
    "gif": "image/gif",
    "bmp": "image/bmp",
    "webp": "image/webp",
}


@router.get("/api/img/{gid}/{fid_and_hash}")
def get_image(gid: str, fid_and_hash: str, request: Request):
    """Serve an image file by gallery ID and content hash.

    URL format: /api/img/{gid}/{fid}-{file_hash}.{ext}

    The file_hash in the URL is the image content hash, enabling immutable
    browser caching. If the hash doesn't match, returns 404.

    Declared sync (not async) on purpose: every step below is blocking I/O
    (SQLite lookups, directory scans, reading the archive), so FastAPI must
    run it in a threadpool. As an async handler it would block the single
    uvicorn event loop and stall every concurrent image request.
    """
    xeH = request.app.state.xeH

    # Parse fid_and_hash: e.g. "0001-abc123def4.jpg"
    try:
        name_part, ext = fid_and_hash.rsplit(".", 1)
        fid, file_hash = name_part.rsplit("-", 1)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid image URL format")

    ext = ext.lower()
    if ext not in MIME_MAP:
        raise HTTPException(status_code=400, detail=f"Unsupported image format: {ext}")

    # Look up task by gid
    from .. import session_store
    guid = session_store.find_guid_by_gid(gid)
    if not guid:
        raise HTTPException(status_code=404, detail="Gallery not found")

    task = xeH._get_active_task(guid)
    cold = task is None
    if cold:
        task = xeH._hydrate_task(guid)

    if task is None:
        raise HTTPException(status_code=404, detail="Task not found")

    try:
        # Get the actual fid (strip leading zeros for lookup)
        lookup_fid = str(int(fid)) if fid.lstrip("0") else fid

        # Validate file_hash matches. An empty map means this task predates
        # the maps being persisted, so rebuild it once from the archive and
        # write it back; a populated map that lacks this fid is a genuine 404.
        task.ensure_file_maps()
        expected_hash = task.fid_2_img_hash_map.get(lookup_fid, "")
        if expected_hash and expected_hash != file_hash:
            raise HTTPException(status_code=404, detail="Image hash mismatch (stale URL)")

        # Find the file
        file_name = task.fid_2_file_name_map.get(lookup_fid, "")
        task_dir = task.get_task_dir()

        if not file_name:
            # Fallback: try to find by fid prefix in task dir
            if os.path.isdir(task_dir):
                for f in sorted(os.listdir(task_dir)):
                    if f.startswith(fid.zfill(len(fid))):
                        file_name = f
                        break

        if not file_name:
            raise HTTPException(status_code=404, detail="Image file not found")

        file_path = os.path.join(task_dir, file_name)

        if os.path.isfile(file_path):
            return FileResponse(
                file_path,
                media_type=MIME_MAP.get(ext, "application/octet-stream"),
                headers={"Cache-Control": IMMUTABLE_CACHE},
            )

        # Try from archive zip. Stream in chunks: a gallery page can be tens of
        # MB, and a single Response() body is written to the socket in one
        # send() with no backpressure checkpoint, which stalls large transfers.
        zip_path = f"{task_dir}.zip"
        if os.path.isfile(zip_path):
            try:
                zf = zipfile.ZipFile(zip_path, "r")
                info = zf.getinfo(file_name)
            except (KeyError, OSError, zipfile.BadZipFile):
                pass
            else:
                media_type = MIME_MAP.get(ext, "application/octet-stream")

                def iter_zip_member():
                    try:
                        with zf.open(info, "r") as member:
                            while True:
                                chunk = member.read(ARCHIVE_CHUNK_SIZE)
                                if not chunk:
                                    break
                                yield chunk
                    finally:
                        zf.close()

                headers = {"Cache-Control": IMMUTABLE_CACHE}
                if info.file_size:
                    headers["Content-Length"] = str(info.file_size)
                return StreamingResponse(
                    iter_zip_member(),
                    media_type=media_type,
                    headers=headers,
                )

        raise HTTPException(status_code=404, detail="Image file not found on disk")
    finally:
        if cold:
            xeH._dehydrate_task(guid)


def _archive_content_disposition(title: str, gid: str) -> str:
    """Return a browser-safe Content-Disposition for archive downloads."""
    raw_name = str(title or gid).strip() or str(gid)
    fallback_name = "".join(
        ch if ch.isascii() and (ch.isalnum() or ch in " _.-") else "_"
        for ch in raw_name
    ).strip(" ._")[:100]
    fallback_name = fallback_name or gid
    if not fallback_name.lower().endswith(".zip"):
        fallback_name = f"{fallback_name}.zip"

    utf8_name = quote(raw_name, safe="!#$&+-.^_`|~")
    if not utf8_name.lower().endswith(".zip"):
        utf8_name = f"{utf8_name}.zip"
    return f"attachment; filename=\"{fallback_name}\"; filename*=UTF-8''{utf8_name}"


@router.get("/api/archive/{gid}")
async def get_archive(gid: str, request: Request):
    """Download a gallery archive zip by gallery ID."""
    xeH = request.app.state.xeH

    from .. import session_store
    guid = session_store.find_guid_by_gid(gid)
    if not guid:
        raise HTTPException(status_code=404, detail="Gallery not found")

    task = xeH._get_active_task(guid)
    cold = task is None
    if cold:
        task = xeH._hydrate_task(guid)

    if task is None:
        raise HTTPException(status_code=404, detail="Task not found")

    try:
        zip_path = f"{task.get_task_dir()}.zip"
        if not os.path.isfile(zip_path):
            # Try to create it on the fly
            try:
                zip_path, _ = task.make_archive(remove=False)
            except Exception:
                raise HTTPException(status_code=404, detail="Archive not available")

        if not os.path.isfile(zip_path):
            raise HTTPException(status_code=404, detail="Archive not available")

        title = task.meta.title if task.meta else gid
        return FileResponse(
            zip_path,
            media_type="application/zip",
            headers={"Content-Disposition": _archive_content_disposition(title, gid)},
        )
    finally:
        if cold:
            xeH._dehydrate_task(guid)
