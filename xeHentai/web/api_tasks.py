"""Task CRUD REST endpoints."""

import traceback
from typing import List, Optional
from fastapi import APIRouter, HTTPException, Query, Request
from starlette.concurrency import run_in_threadpool

from ..const import ERR_TASK_NOT_FOUND, ERR_TASK_BUSY
from .models import (
    TaskCreateRequest,
    TaskBulkRequest,
    TaskListParams,
    TaskRetryRequest,
    TaskRefetchMetaRequest,
    TaskRefetchMetaResponse,
    TaskItemResponse,
    TaskDetailResponse,
    ImageInfo,
    PaginatedResponse,
    SuccessResponse,
)

router = APIRouter(prefix="/api/tasks", tags=["tasks"])


def _parse_states(states_str: Optional[str]) -> Optional[List[int]]:
    """Parse comma-separated state string into list of ints."""
    if not states_str:
        return None
    result = []
    for part in states_str.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            result.append(int(part))
        except ValueError:
            # Legacy string level — look up the constant directly
            from ..const import (
                TASK_STATE_FINISHED, TASK_STATE_FAILED, TASK_STATE_PAUSED,
                TASK_STATE_WAITING, TASK_STATE_DOWNLOAD,
                TASK_STATE_HAS_NEW_VERSION,
            )
            _map = {
                "finished": TASK_STATE_FINISHED, "failed": TASK_STATE_FAILED,
                "paused": TASK_STATE_PAUSED, "waiting": TASK_STATE_WAITING,
                "download": TASK_STATE_DOWNLOAD,
                "has_new_version": TASK_STATE_HAS_NEW_VERSION,
            }
            mapped = _map.get(part.strip().lower())
            if mapped is not None:
                result.append(mapped)
    return result or None


def _parse_tags(tags_str: Optional[str]) -> Optional[List[str]]:
    """Parse comma-separated tag string into list of strings."""
    if not tags_str:
        return None
    result = [t.strip() for t in tags_str.split(",") if t.strip()]
    return result or None


def _task_to_item(task_dict: dict) -> TaskItemResponse:
    return TaskItemResponse(
        guid=task_dict.get("guid", ""),
        gid=task_dict.get("gid", ""),
        url=task_dict.get("url", ""),
        phase_state=task_dict.get("phase_state", 0),
        title=task_dict.get("title", "") or "",
        total=task_dict.get("total", 0),
        done=task_dict.get("done", 0),
    )


@router.get("", response_model=PaginatedResponse)
async def list_tasks(
    request: Request,
    states: Optional[str] = Query(None, description="Comma-separated phase_state ints"),
    tags: Optional[str] = Query(None, description="Comma-separated tags (OR match)"),
    gid: Optional[str] = Query(None),
    url: Optional[str] = Query(None),
    f_search: Optional[str] = Query(None, description="Space-separated search terms (title + tags, ALL must match)"),
    offset: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=1000),
    order_by: str = Query("updated_at"),
    order_dir: str = Query("DESC", pattern="^(ASC|DESC)$"),
):
    """List tasks with optional filtering and pagination."""
    xeH = request.app.state.xeH
    parsed_states = _parse_states(states)
    parsed_tags = _parse_tags(tags)
    if f_search:
        f_search = f_search.replace('$', '')

    from .. import session_store

    # Same offload as the UI route: keep the event loop free while SQLite runs.
    total, rows = await run_in_threadpool(
        session_store.query_tasks,
        states=parsed_states,
        tags=parsed_tags,
        gid=gid,
        url=url,
        q=f_search,
        offset=offset,
        limit=limit,
        order_by=order_by,
        order_dir=order_dir,
    )

    items = []
    for row in rows:
        guid = row.get("guid", "")
        item = {
            "guid": guid,
            "gid": row.get("gid", ""),
            "url": row.get("url", ""),
            "phase_state": int(row.get("phase_state", 0)),
            "title": row.get("title", "") or "",
            "total": int(row.get("total", 0) or 0),
            "done": 0,
        }
        active = xeH._get_active_task(guid)
        if active is not None:
            item["done"] = len(active._flist_done)
            item["phase_state"] = active.state
            item["total"] = active.meta.total if active.meta else item["total"]
        items.append(_task_to_item(item))

    return PaginatedResponse(total=total, items=items)


@router.post("", response_model=SuccessResponse, status_code=201)
async def create_task(body: TaskCreateRequest, request: Request):
    """Add a new download task."""
    xeH = request.app.state.xeH
    cfg_overrides = body.model_dump(exclude_none=True)
    url = cfg_overrides.pop("url")

    ret, guid = xeH.add_task(url, **cfg_overrides)
    if ret != 0:
        raise HTTPException(status_code=400, detail=f"Failed to add task (code={ret})")
    return SuccessResponse(message="Task created", guid=guid)


@router.post("/bulk", response_model=SuccessResponse, status_code=201)
async def create_tasks_bulk(body: TaskBulkRequest, request: Request):
    """Add multiple download tasks in bulk."""
    xeH = request.app.state.xeH
    cfg_overrides = body.model_dump(exclude_none=True)
    urls = cfg_overrides.pop("urls")

    ret, guids = xeH.add_tasks(urls, **cfg_overrides)
    if ret != 0:
        raise HTTPException(status_code=400, detail=f"Failed to add tasks (code={ret})")
    return SuccessResponse(message=f"{len(guids)} tasks created")


@router.post("/retry", response_model=SuccessResponse)
async def retry_tasks(body: TaskRetryRequest, request: Request):
    """Retry failed tasks matching the given criteria."""
    xeH = request.app.state.xeH
    ret, _ = xeH.retry_tasks(guid=body.guid, guids=body.guids, gid=body.gid, url=body.url)
    if ret != 0:
        raise HTTPException(status_code=400, detail=f"Retry failed (code={ret})")
    return SuccessResponse(message="Tasks retried")


@router.post(
    "/refetch_meta",
    response_model=TaskRefetchMetaResponse,
    status_code=202,
)
async def refetch_tasks_meta(body: TaskRefetchMetaRequest, request: Request):
    """Queue metadata refetches for up to 1000 tasks.

    The actual page fetches run on the shared meta queue, so this endpoint
    returns immediately and respects the global page rate limit / IP-ban gate.
    """
    xeH = request.app.state.xeH
    guids = list(dict.fromkeys(body.guids))

    def _queue() -> dict:
        queued = 0
        not_found = []
        busy = []
        failed = []
        for guid in guids:
            ret = xeH.refetch_task_meta_async(guid)
            if ret == 0:
                queued += 1
            elif ret == ERR_TASK_NOT_FOUND:
                not_found.append(guid)
            elif ret == ERR_TASK_BUSY:
                busy.append(guid)
            else:
                failed.append(guid)
        return {
            "queued": queued,
            "not_found": not_found,
            "busy": busy,
            "failed": failed,
        }

    result = await run_in_threadpool(_queue)
    return TaskRefetchMetaResponse(
        message="Queued %d of %d metadata refetches"
        % (result["queued"], len(guids)),
        **result,
    )


@router.get("/{guid}", response_model=TaskDetailResponse)
async def get_task(guid: str, request: Request):
    """Get full task detail by GUID."""
    xeH = request.app.state.xeH

    # Try active first, then hydrate from DB
    task = xeH._get_active_task(guid)
    cold = task is None
    if cold:
        task = xeH._hydrate_task(guid)

    if task is None:
        raise HTTPException(status_code=404, detail="Task not found")

    try:
        return TaskDetailResponse(
            guid=task.guid,
            gid=task.gid,
            url=task.url,
            phase_state=task.state,
            title=task.meta.title if task.meta else "",
            title_japanese=task.meta.title_japanese if task.meta else None,
            posted=task.meta.posted if task.meta else None,
            language=task.meta.language if task.meta else "",
            language_translated=(
                task.meta.language_translated if task.meta else False
            ),
            category=task.meta.category if task.meta else "",
            parent=task.meta.parent if task.meta else None,
            rating_count=task.meta.rating_count if task.meta else 0,
            rating_average=task.meta.rating_average if task.meta else None,
            total=task.meta.total if task.meta else 0,
            done=len(task._flist_done),
            tags=task.meta.tags if task.meta else [],
            newer_versions=task.meta.newer_versions if task.meta else [],
            download_ori=task.config.get("download_ori", False),
        )
    finally:
        if cold:
            xeH._dehydrate_task(guid)


@router.delete("/{guid}", response_model=SuccessResponse)
async def delete_task(guid: str, request: Request):
    """Delete a task. Cannot delete a running task."""
    xeH = request.app.state.xeH

    # Check if running
    tc = xeH._task_control
    if guid in tc._running_set:
        raise HTTPException(status_code=409, detail="Cannot delete a running task")

    xeH.del_task(guid)
    return SuccessResponse(message="Task deleted")


@router.post("/{guid}/pause", response_model=SuccessResponse)
async def pause_task(guid: str, request: Request):
    """Pause a task."""
    xeH = request.app.state.xeH
    ret = xeH.pause_task(guid)
    if ret != 0:
        raise HTTPException(status_code=400, detail=f"Failed to pause task (code={ret})")
    return SuccessResponse(message="Task paused")


@router.post("/{guid}/resume", response_model=SuccessResponse)
async def resume_task(guid: str, request: Request):
    """Resume a paused task."""
    xeH = request.app.state.xeH
    ret = xeH.resume_task(guid)
    if ret != 0:
        raise HTTPException(status_code=400, detail=f"Failed to resume task (code={ret})")
    return SuccessResponse(message="Task resumed")


@router.post("/{guid}/refetch_meta", response_model=SuccessResponse)
async def refetch_task_meta(guid: str, request: Request):
    """Re-fetch the gallery page now to refresh title/tags/newer-versions."""
    xeH = request.app.state.xeH
    ret, err = await run_in_threadpool(xeH.refetch_task_meta, guid)
    if ret == ERR_TASK_NOT_FOUND:
        raise HTTPException(status_code=404, detail="Task not found")
    if ret == ERR_TASK_BUSY:
        raise HTTPException(status_code=409, detail="Cannot refetch meta while the task is running")
    if ret != 0:
        raise HTTPException(status_code=400, detail=err or "Refetch failed")
    return SuccessResponse(message="Meta refreshed")


@router.get("/{guid}/images", response_model=List[ImageInfo])
async def get_task_images(guid: str, request: Request):
    """Get list of image URLs for a task (content-addressed URLs)."""
    xeH = request.app.state.xeH

    task = xeH._get_active_task(guid)
    cold = task is None
    if cold:
        task = xeH._hydrate_task(guid)

    if task is None:
        raise HTTPException(status_code=404, detail="Task not found")

    try:
        total = task.meta.total if task.meta else 0
        if total == 0:
            return []

        images: List[ImageInfo] = []
        zfill_width = len(str(total))

        for fid in range(1, total + 1):
            fid_str = str(fid).zfill(zfill_width)
            file_hash = task.fid_2_img_hash_map.get(str(fid), "")
            file_name = task.fid_2_file_name_map.get(str(fid), "")

            if not file_name or not file_hash:
                continue

            ext = file_name.rsplit(".", 1)[-1] if "." in file_name else "jpg"
            url = f"/api/img/{task.gid}/{fid_str}-{file_hash}.{ext}"

            images.append(ImageInfo(
                fid=fid_str,
                url=url,
                file_name=file_name,
                file_hash=file_hash,
            ))

        return images
    finally:
        if cold:
            xeH._dehydrate_task(guid)
