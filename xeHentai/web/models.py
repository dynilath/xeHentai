"""Pydantic models for xeHentai REST API request/response schemas."""

from datetime import datetime
from typing import Any, Dict, List, Optional
from pydantic import BaseModel, Field, field_validator


# ── Task ────────────────────────────────────────────────────────────────────

class TaskCreateRequest(BaseModel):
    url: str = Field(..., description="Gallery URL to download")
    download_ori: Optional[bool] = None
    delete_task_files: Optional[bool] = None
    jpn_title: Optional[bool] = None
    dir: Optional[str] = None
    proxy_image_only: Optional[bool] = None
    proxy_image: Optional[bool] = None
    scan_thread_cnt: Optional[int] = None
    download_thread_cnt: Optional[int] = None
    page_retry: Optional[int] = None
    page_timeout: Optional[int] = None
    download_retry: Optional[int] = None
    download_timeout: Optional[int] = None


class TaskBulkRequest(BaseModel):
    urls: List[str] = Field(..., min_length=1, description="List of gallery URLs")
    download_ori: Optional[bool] = None
    delete_task_files: Optional[bool] = None
    jpn_title: Optional[bool] = None
    dir: Optional[str] = None
    proxy_image_only: Optional[bool] = None
    proxy_image: Optional[bool] = None
    scan_thread_cnt: Optional[int] = None
    download_thread_cnt: Optional[int] = None
    page_retry: Optional[int] = None
    page_timeout: Optional[int] = None
    download_retry: Optional[int] = None
    download_timeout: Optional[int] = None
    enqueue_existed: Optional[bool] = None


class TaskListParams(BaseModel):
    states: Optional[str] = Field(None, description="Comma-separated phase_state ints or legacy level name")
    tags: Optional[str] = Field(None, description="Comma-separated tag strings (OR match)")
    gid: Optional[str] = None
    url: Optional[str] = None
    offset: int = Field(0, ge=0)
    limit: int = Field(100, ge=1, le=1000)
    order_by: str = Field("updated_at", description="Column to sort by")
    order_dir: str = Field("DESC", pattern="^(ASC|DESC)$")


class TaskRetryRequest(BaseModel):
    guid: Optional[str] = None
    guids: Optional[List[str]] = None
    gid: Optional[str] = None
    url: Optional[str] = None


class TaskRefetchMetaRequest(BaseModel):
    guids: List[str] = Field(..., min_length=1, max_length=1000)


class TaskRefetchMetaResponse(BaseModel):
    message: str
    queued: int = 0
    not_found: List[str] = Field(default_factory=list)
    busy: List[str] = Field(default_factory=list)
    failed: List[str] = Field(default_factory=list)


class ImageInfo(BaseModel):
    fid: str
    url: str
    file_name: str
    file_hash: str


class TaskItemResponse(BaseModel):
    guid: str
    gid: str
    url: str
    phase_state: int
    title: str
    total: int
    done: int


class TaskDetailResponse(BaseModel):
    guid: str
    gid: str
    url: str
    phase_state: int
    title: str
    title_japanese: Optional[str] = None
    posted: Optional[datetime] = None
    language: str = ""
    language_translated: bool = False
    category: str = ""
    parent: Optional[Dict[str, Any]] = None
    rating_count: int = 0
    rating_average: Optional[float] = None
    total: int
    done: int
    tags: List[Any] = Field(default_factory=list)
    newer_versions: List[Dict[str, Any]] = Field(default_factory=list)
    download_ori: bool = False


class PaginatedResponse(BaseModel):
    total: int
    items: List[TaskItemResponse]


# ── Config ──────────────────────────────────────────────────────────────────

class ConfigResponse(BaseModel):
    dir: str = "."
    download_ori: bool = False
    jpn_title: bool = True
    proxy: str = ""
    proxy_image: bool = True
    proxy_image_only: bool = False
    scan_thread_cnt: int = 1
    download_thread_cnt: int = 5
    async_task_concurrency: int = 1
    page_interval: float = 0.5
    page_retry: int = 3
    page_timeout: int = 10
    download_retry: int = 5
    download_timeout: int = 8
    log_path: str = "eh.log"
    log_level_console: str = "DEBUG"
    log_level_file: str = "DEBUG"
    delete_task_files: bool = False
    subscription_enabled: bool = True
    subscription_check_interval: float = 24.0
    subscription_check_pacing: float = 5.0


class ConfigUpdateRequest(BaseModel):
    dir: Optional[str] = None
    download_ori: Optional[bool] = None
    jpn_title: Optional[bool] = None
    proxy: Optional[str] = None
    proxy_image: Optional[bool] = None
    proxy_image_only: Optional[bool] = None
    scan_thread_cnt: Optional[int] = None
    download_thread_cnt: Optional[int] = None
    async_task_concurrency: Optional[int] = None
    page_interval: Optional[float] = None
    page_retry: Optional[int] = None
    page_timeout: Optional[int] = None
    download_retry: Optional[int] = None
    download_timeout: Optional[int] = None
    log_path: Optional[str] = None
    log_level_console: Optional[str] = None
    log_level_file: Optional[str] = None
    delete_task_files: Optional[bool] = None
    subscription_enabled: Optional[bool] = None
    subscription_check_interval: Optional[float] = Field(None, ge=0.1)
    subscription_check_pacing: Optional[float] = Field(None, ge=0)

    @field_validator("log_path")
    @classmethod
    def _check_log_path_template(cls, value):
        """Validate strftime directives so a bad template is a 422, not a 500."""
        if value is None:
            return None
        from ..util.logger import validate_log_path_template

        return validate_log_path_template(value)


# ── Subscriptions ───────────────────────────────────────────────────────────

class SubscriptionCreateRequest(BaseModel):
    url: str = Field(..., description="Gallery URL to subscribe to")


class SubscriptionItemResponse(BaseModel):
    id: int
    gid: str
    url: str
    title: str = ""
    enabled: bool = True
    last_check_at: Optional[int] = None
    next_check_at: int = 0
    last_status: str = ""
    last_error: str = ""
    last_new_version_url: str = ""
    version_count: int = 0
    created_at: int = 0
    task_guid: Optional[str] = None


# ── System ──────────────────────────────────────────────────────────────────

class InfoResponse(BaseModel):
    version: str
    threads_zombie: int = 0
    threads_running: int = 0
    queue_pending: int = 0
    queue_finished: int = 0
    queue_waiting: int = 0
    queue_processing: int = 0
    proxy_enabled: bool = False
    proxy_server: str = ""
    has_login: bool = False


class SystemStatusGroup(BaseModel):
    count: int
    state_name: str


class SystemStatusResponse(BaseModel):
    waiting: Dict[str, SystemStatusGroup] = Field(default_factory=dict)
    processing: Dict[str, SystemStatusGroup] = Field(default_factory=dict)
    processed: Dict[str, SystemStatusGroup] = Field(default_factory=dict)


# ── Generic ─────────────────────────────────────────────────────────────────

class ErrorResponse(BaseModel):
    detail: str


class SuccessResponse(BaseModel):
    message: str
    guid: Optional[str] = None
