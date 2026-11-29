#!/usr/bin/env python
# coding:utf-8
# Contributor:
#      fffonion        <fffonion@gmail.com>

import logging
import os
from datetime import datetime
from typing import Callable, Optional, Union


def safestr(s):
    if isinstance(s, bytes):
        s = s.decode("utf-8")
    return s


def render_log_path(template: str, now: Optional[datetime] = None) -> str:
    """Render an ``strftime``-style log path template against *now*.

    ``now`` defaults to ``datetime.now()`` (local time), matching the way
    syslog-style names are usually read by humans.  A template without any
    time directive renders to a constant path, so callers that only want the
    old fixed-file behaviour keep working unchanged.
    """
    return (now or datetime.now()).strftime(template)


def validate_log_path_template(template: str) -> str:
    """Validate a log path template and return it stripped.

    Raises ``ValueError`` with a human-readable message when the template
    cannot be rendered.  Windows' ``strftime`` rejects unknown directives
    (``%s``, ``%q``, ...) with ``ValueError: Invalid format string``, so
    validating eagerly turns a midnight-only failure into a config error.
    """
    if template is None:
        raise ValueError("log path must not be null")
    if not isinstance(template, str):
        raise ValueError("log path must be a string")
    template = template.strip()
    if not template:
        raise ValueError("log path must not be empty")
    try:
        render_log_path(template)
    except (ValueError, TypeError, OverflowError, OSError) as ex:
        raise ValueError(
            "invalid log path template %r: %s "
            "(use strftime directives such as %%Y%%m%%d; "
            "write a literal %% as %%%%)" % (template, ex)
        ) from None
    return template


def ensure_parent_dir(path: str) -> None:
    """Create the directory that will hold *path* if it does not exist yet."""
    parent = os.path.dirname(os.path.abspath(path))
    if parent and not os.path.isdir(parent):
        os.makedirs(parent, exist_ok=True)


class TimedPathFileHandler(logging.FileHandler):
    """A ``FileHandler`` whose target path is re-rendered for every record.

    The path template is evaluated lazily (in ``emit``), so a path such as
    ``log/eh-%Y%m%d.log`` switches to the new file by itself once the clock
    crosses midnight.  Two properties matter:

    * Nothing is ever renamed or deleted.  Rotation is "open the new file,
      then close the old one", which on Windows keeps external readers
      (tail, editors, AV scanners) from blocking the switch - the exact
      reason ``RotatingFileHandler`` fails there.
    * If the new file cannot be opened (permissions, full disk) the old
      stream is kept, so logging continues instead of dying at midnight.
    """

    def __init__(
        self,
        template: str,
        encoding: str = "utf-8",
        now: Optional[Callable[[], datetime]] = None,
    ):
        # Set the fields _render_target() needs before the base class opens
        # the file (FileHandler.__init__ with delay=False touches baseFilename).
        self._template = template
        self._now = now or datetime.now
        self._cache_second: Optional[int] = None
        self._cache_path: str = ""
        initial = self._render_target()
        ensure_parent_dir(initial)
        super().__init__(initial, mode="a", encoding=encoding)

    def _render_target(self) -> str:
        """Return the absolute path for the current instant (1 s cache)."""
        now = self._now()
        try:
            second = int(now.timestamp())
        except (OverflowError, ValueError, OSError):
            # Naive/odd clocks: skip the cache rather than fail.
            second = None
        if second is not None and second == self._cache_second and self._cache_path:
            return self._cache_path
        path = os.path.abspath(now.strftime(self._template))
        self._cache_second = second
        self._cache_path = path
        return path

    def emit(self, record: logging.LogRecord) -> None:
        try:
            target = self._render_target()
        except Exception:  # never let a clock quirk drop a record
            target = self.baseFilename
        if target != self.baseFilename:
            self._switch_to(target, record)
        super().emit(record)

    def _switch_to(self, target: str, record: logging.LogRecord) -> None:
        """Open *target* and retire the previous stream (called under the lock)."""
        old_base, old_stream = self.baseFilename, self.stream
        try:
            ensure_parent_dir(target)
            self.baseFilename = target
            new_stream = self._open()
        except OSError:
            # Roll back so the previous file keeps receiving records.
            self.baseFilename = old_base
            self.stream = old_stream
            self.handleError(record)
            return
        self.stream = new_stream
        if old_stream is not None and old_stream is not new_stream:
            try:
                old_stream.close()
            except Exception:
                pass


class Logger(object):
    def __init__(self, name: str = "xeHentai"):
        self._logger = logging.getLogger(name)
        self._logger.propagate = False
        self._logger.handlers.clear()
        self._logger.setLevel(logging.INFO)

        self._console_level = logging.INFO
        self._file_level = logging.INFO

        self._console_handler = self._build_console_handler()
        self._logger.addHandler(self._console_handler)
        self._file_handler: Optional[logging.FileHandler] = None
        self._log_template: Optional[str] = None
        self._log_rendered: Optional[str] = None
        self._sync_logger_level()

    def _build_console_handler(self) -> logging.Handler:
        try:
            from rich.logging import RichHandler

            handler = RichHandler(
                show_time=False,
                show_level=True,
                show_path=False,
                rich_tracebacks=True,
                markup=False,
            )
            handler.setFormatter(logging.Formatter("%(message)s"))
            handler.setLevel(self._console_level)
            return handler
        except Exception:
            handler = logging.StreamHandler()
            handler.setFormatter(
                logging.Formatter(
                    "%(levelname)-8s %(message)s"
                )
            )
            handler.setLevel(self._console_level)
            return handler

    def _sync_logger_level(self):
        level = self._console_level
        if self._file_handler is not None:
            level = min(level, self._file_level)
        self._logger.setLevel(level)

    @staticmethod
    def _normalize_level(level: Union[int, str]):
        if isinstance(level, int):
            return level
        if isinstance(level, str):
            mapped = logging.getLevelName(level.upper())
            if isinstance(mapped, int):
                return mapped
        raise ValueError("Invalid log level: %s" % level)

    def cleanup(self):
        if self._file_handler:
            self._logger.removeHandler(self._file_handler)
            self._file_handler.close()
            self._file_handler = None
            self._log_template = None
            self._log_rendered = None
            self._sync_logger_level()

    def setLevel(self, level: Union[int, str]):
        normalized = self._normalize_level(level)
        self._console_level = normalized
        self._file_level = normalized
        self._console_handler.setLevel(normalized)
        if self._file_handler:
            self._file_handler.setLevel(normalized)
        self._sync_logger_level()

    def set_console_level(self, level: Union[int, str]):
        normalized = self._normalize_level(level)
        self._console_level = normalized
        self._console_handler.setLevel(normalized)
        self._sync_logger_level()

    def set_file_level(self, level: Union[int, str]):
        normalized = self._normalize_level(level)
        self._file_level = normalized
        if self._file_handler:
            self._file_handler.setLevel(normalized)
        self._sync_logger_level()

    def set_log_path(self, fpath: str):
        """Point the file handler at *fpath*, which may contain time fields.

        ``fpath`` is an ``strftime`` template (e.g. ``log/eh-%Y%m%d.log``);
        a plain path keeps the historical single-file behaviour.  Calling
        this with the same template and rendered path is a no-op, so config
        PATCHes that don't touch logging never close/reopen the file.
        """
        template = (fpath or "").strip() or "eh.log"
        try:
            rendered = os.path.abspath(render_log_path(template))
        except (ValueError, TypeError, OverflowError, OSError) as ex:
            self._logger.warning(
                "invalid log path template %r (%s); keeping the previous log file",
                fpath,
                ex,
            )
            return

        if (
            self._file_handler is not None
            and self._log_template == template
            and self._log_rendered == rendered
        ):
            return

        # Detach the old handler first (so no record is written twice), but keep
        # its stream open until the replacement is known to work.
        previous = self._file_handler
        if previous is not None:
            self._logger.removeHandler(previous)
            self._file_handler = None

        try:
            ensure_parent_dir(rendered)
            handler = TimedPathFileHandler(template, encoding="utf-8")
        except OSError as ex:
            # A template can render fine yet still be unusable on disk (bad
            # characters, permissions).  Restore the previous handler instead of
            # taking the whole process down on startup.
            if previous is not None:
                self._logger.addHandler(previous)
                self._file_handler = previous
            self._logger.warning(
                "cannot open log file %r (%s); keeping the previous log file",
                rendered,
                ex,
            )
            self._sync_logger_level()
            return
        if previous is not None:
            previous.close()
        handler.setLevel(self._file_level)
        handler.setFormatter(
            logging.Formatter(
                "[%(asctime)s] %(levelname)s %(message)s", datefmt="%b %d %H:%M:%S"
            )
        )
        self._logger.addHandler(handler)
        self._file_handler = handler
        self._log_template = template
        self._log_rendered = rendered
        self._sync_logger_level()

    def debug(self, msg, *args, **kwargs):
        self._logger.debug(msg, *args, **kwargs)

    def info(self, msg, *args, **kwargs):
        self._logger.info(msg, *args, **kwargs)

    def warning(self, msg, *args, **kwargs):
        self._logger.warning(msg, *args, **kwargs)

    def error(self, msg, *args, **kwargs):
        self._logger.error(msg, *args, **kwargs)

    def exception(self, msg, *args, **kwargs):
        self._logger.exception(msg, *args, **kwargs)

    def critical(self, msg, *args, **kwargs):
        self._logger.critical(msg, *args, **kwargs)
