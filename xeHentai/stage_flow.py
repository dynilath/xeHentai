#!/usr/bin/env python
# coding:utf-8

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from .const import TASK_STATE_FAILED


class TaskControlFlow(BaseException):
    """Base type for task control-flow exceptions.
    It's not inherited from Exception class to distinguish 
    from regular exceptions that should be treated as task failures.
    """

    def __init__(self, reason: Optional[str] = None, *, result=None):
        super().__init__(reason or self.__class__.__name__)
        self.reason = reason
        self.result = result


class TaskControlFlowWithDelay(TaskControlFlow):
    """Base for control-flow exceptions that carry a retry delay."""

    def __init__(self, reason: Optional[str] = None, *, delay: float = 0.0, result=None):
        super().__init__(reason, result=result)
        self.delay = delay


class TaskReschedule(TaskControlFlowWithDelay):
    """Trigger task-level reschedule handled by task entry loop."""


class TaskPause(TaskControlFlowWithDelay):
    """Pause dispatching until a global cooldown expires (e.g. an IP ban).

    Unlike ``TaskReschedule`` this does not keep a worker slot while waiting;
    the task is re-queued and the scheduler gate holds all new dispatches.
    """

    def __init__(self, reason: Optional[str] = None, *, retry_after: float = 0.0, result=None):
        try:
            retry_after = max(0.0, float(retry_after))
        except (TypeError, ValueError):
            retry_after = 0.0
        super().__init__(reason, delay=retry_after, result=result)
        self.retry_after = retry_after


class StageRetry(TaskControlFlowWithDelay):
    """Trigger stage-level retry handled by stage_retry_scope."""


class TaskNewVersion(TaskControlFlow):
    """Signal task migration to a new version of the same gallery."""
    
    def __init__(self, new_version_url: str, reason: Optional[str] = None, *, result=None):
        super().__init__(reason, result=result)
        self.new_version_url = new_version_url


class TaskFailed(TaskControlFlow):
    """Signal terminal task failure."""

    def __init__(self, reason: Optional[str] = None, *, task_state: int = TASK_STATE_FAILED, result=None):
        super().__init__(reason, result=result)
        self.task_state = task_state


class TaskFinished(TaskControlFlow):
    """Signal normal task completion."""


class TaskAbort(TaskControlFlow):
    """Signal non-failure abort flow (pause/shutdown/migration control)."""


class TaskRetry(TaskControlFlowWithDelay):
    """Trigger task-level retry handled by task entry loop."""


class StageSkip(TaskControlFlow):
    """Signal a local skip in stage-level flow."""


class ScanDownloadRetry(TaskControlFlowWithDelay):
    """Retry the combined scan-download pipeline step with refreshed context."""


class ScanDownloadSkip(TaskControlFlow):
    """Skip the combined scan-download pipeline step, usually due to dumplicated or existing files."""

@dataclass
class GetMetaResult:
    migrated: bool = False


@dataclass
class ScanPageResult:
    page_count: int = 0


@dataclass
class ScanImageResult:
    fid: str
    page_url: str
    img_url: str
    reload_url: str


@dataclass
class DownloadResult:
    img_url: str
    reload_url: Optional[str] = None


@dataclass
class ArchiveResult:
    archive_path: Optional[str] = None
