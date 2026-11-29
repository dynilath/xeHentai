#!/usr/bin/env python
# coding:utf-8
"""Self-check for time-templated log paths (``logging.path``).

Verifies the syslog-style behaviour added to ``xeHentai.util.logger``:

* a template without time fields keeps the old single-file behaviour;
* a template with time fields switches to a new file when the clock moves
  past the field boundary (midnight for ``%Y%m%d``), without renaming or
  deleting anything and without losing or duplicating records;
* the retired file's handle is really released (Windows would refuse to
  delete it otherwise);
* invalid templates are rejected with a readable error, both by the helper
  and by the pydantic config models;
* concurrent writers never lose a record across a switch.

Runs on the system Python 3.14 (the repo's ``.venv`` may point elsewhere):

    python scripts/log_rollover_check.py
"""

import logging
import os
import shutil
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from xeHentai.util.logger import (  # noqa: E402
    TimedPathFileHandler,
    render_log_path,
    validate_log_path_template,
)

_FAILS = []


def check(name):
    def _decorator(fn):
        try:
            fn()
        except Exception as ex:  # noqa: BLE001 - a failing check must not abort the rest
            _FAILS.append((name, ex))
            print("FAIL %-46s %s: %s" % (name, type(ex).__name__, ex))
        else:
            print("ok   %s" % name)
        return fn

    return _decorator


class FakeClock:
    """Callable clock so a 24h jump costs no wall-clock time."""

    def __init__(self, start):
        self.now = start

    def __call__(self):
        return self.now

    def advance(self, **kwargs):
        self.now = self.now + timedelta(**kwargs)


def _count_lines(path):
    with open(path, "r", encoding="utf-8") as fh:
        return sum(1 for line in fh if line.strip())


def _new_logger(name):
    logger = logging.getLogger(name)
    logger.propagate = False
    logger.handlers.clear()
    logger.setLevel(logging.DEBUG)
    return logger


def _attach(logger, handler):
    handler.setFormatter(logging.Formatter("%(message)s"))
    logger.addHandler(handler)
    return handler


def _detach(logger, handler):
    logger.removeHandler(handler)
    handler.close()


def _platform_rejects(template):
    try:
        datetime.now().strftime(template)
    except (ValueError, TypeError):
        return True
    return False


def main():
    workdir = tempfile.mkdtemp(prefix="xeh-logcheck-")
    try:
        _run(workdir)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)

    print("")
    if _FAILS:
        print("%d check(s) failed" % len(_FAILS))
        return 1
    print("all checks passed")
    return 0


def _run(workdir):
    @check("render: %Y%m%d expands to today")
    def _render():
        name = render_log_path("eh-%Y%m%d.log")
        if name != "eh-%s.log" % datetime.now().strftime("%Y%m%d"):
            raise AssertionError("unexpected render: %s" % name)

    @check("render: fixed path is unchanged")
    def _render_fixed():
        if render_log_path("eh.log") != "eh.log":
            raise AssertionError("fixed path must pass through")

    @check("validate: fixed path accepted and stripped")
    def _valid_fixed():
        if validate_log_path_template("  eh.log  ") != "eh.log":
            raise AssertionError("strip failed")

    @check("validate: time template accepted")
    def _valid_template():
        if validate_log_path_template("log/eh-%Y%m%d.log") != "log/eh-%Y%m%d.log":
            raise AssertionError("template mangled")

    @check("validate: empty path rejected")
    def _invalid_empty():
        try:
            validate_log_path_template("   ")
        except ValueError:
            return
        raise AssertionError("empty path was accepted")

    @check("validate: bad directive rejected with %% hint")
    def _invalid_directive():
        # %q/%s are rejected by Windows' strftime; skip where the platform
        # implements them as literal pass-through.
        if not _platform_rejects("eh-%q.log"):
            print("     (skipped: platform accepts %q)")
            return
        try:
            validate_log_path_template("eh-%q.log")
        except ValueError as ex:
            if "%%" not in str(ex):
                raise AssertionError("error message lacks %%-escape hint: %s" % ex)
            return
        raise AssertionError("invalid directive was accepted")

    @check("handler: fixed path writes exactly one file")
    def _fixed_file():
        path = os.path.join(workdir, "fixed.log")
        logger = _new_logger("xeh-check-fixed")
        handler = _attach(logger, TimedPathFileHandler(path))
        try:
            for i in range(3):
                logger.info("line %d", i)
        finally:
            _detach(logger, handler)
        files = [n for n in os.listdir(workdir) if n.startswith("fixed")]
        if files != ["fixed.log"]:
            raise AssertionError("unexpected files: %s" % files)
        if _count_lines(path) != 3:
            raise AssertionError("lost records")

    @check("handler: %S template rolls over on the real clock")
    def _second_rollover():
        sub = os.path.join(workdir, "sec")
        logger = _new_logger("xeh-check-sec")
        handler = _attach(logger, TimedPathFileHandler(os.path.join(sub, "s-%S.log")))
        try:
            logger.info("first")
            time.sleep(1.15)
            logger.info("second")
        finally:
            _detach(logger, handler)
        files = sorted(os.listdir(sub))
        if len(files) != 2:
            raise AssertionError("expected 2 files, got %s" % files)
        total = sum(_count_lines(os.path.join(sub, n)) for n in files)
        if total != 2:
            raise AssertionError("expected 2 records, got %d" % total)

    @check("handler: fake clock jumps a day, old file released")
    def _day_jump():
        sub = os.path.join(workdir, "day")
        os.makedirs(sub, exist_ok=True)
        clock = FakeClock(datetime(2026, 11, 29, 23, 59, 59))
        logger = _new_logger("xeh-check-day")
        handler = _attach(
            logger, TimedPathFileHandler(os.path.join(sub, "eh-%Y%m%d.log"), now=clock)
        )
        try:
            logger.info("before midnight")
            first = handler.baseFilename
            clock.advance(seconds=2)  # 2026-11-30 00:00:01
            logger.info("after midnight")
            if handler.baseFilename == first:
                raise AssertionError("path did not switch")
            if os.path.basename(first) != "eh-20261129.log":
                raise AssertionError("bad first name: %s" % first)
            if os.path.basename(handler.baseFilename) != "eh-20261130.log":
                raise AssertionError("bad second name: %s" % handler.baseFilename)
            # The retired file must not be held open any more: on Windows an
            # open handle would make this removal fail.
            os.remove(first)
        finally:
            _detach(logger, handler)
        if _count_lines(handler.baseFilename) != 1:
            raise AssertionError("new file lost its record")

    @check("handler: nested directories are created")
    def _nested_dir():
        template = os.path.join(workdir, "nested", "%Y", "eh-%m%d.log")
        logger = _new_logger("xeh-check-nested")
        handler = _attach(logger, TimedPathFileHandler(template))
        try:
            logger.info("nested")
        finally:
            _detach(logger, handler)
        if not os.path.isfile(handler.baseFilename):
            raise AssertionError("file not created: %s" % handler.baseFilename)
        if _count_lines(handler.baseFilename) != 1:
            raise AssertionError("lost record")

    @check("handler: unwritable target keeps logging to the old file")
    def _unwritable():
        sub = os.path.join(workdir, "ro")
        os.makedirs(sub, exist_ok=True)
        clock = FakeClock(datetime(2026, 11, 29, 23, 59, 59))
        logger = _new_logger("xeh-check-ro")
        handler = _attach(
            logger, TimedPathFileHandler(os.path.join(sub, "eh-%Y%m%d.log"), now=clock)
        )
        try:
            logger.info("ok")
            # A file where the next day's directory would go makes _open fail.
            blocker = os.path.join(sub, "blocker")
            with open(blocker, "w", encoding="utf-8") as fh:
                fh.write("x")
            handler._template = os.path.join(blocker, "eh-%Y%m%d.log")
            handler._cache_path = ""
            logging.raiseExceptions = False  # keep the check output clean
            try:
                logger.info("after failure")
            finally:
                logging.raiseExceptions = True
            if handler.stream is None:
                raise AssertionError("handler lost its stream")
            if "after failure" not in open(handler.baseFilename, "r", encoding="utf-8").read():
                raise AssertionError("record after failed switch was lost")
        finally:
            _detach(logger, handler)

    @check("handler: 4 threads x 250 records survive a switch")
    def _concurrent():
        sub = os.path.join(workdir, "threads")
        os.makedirs(sub, exist_ok=True)

        class HalfwayClock(FakeClock):
            """Jumps past midnight once half the records have been written."""

            def __init__(self, start, flip_after):
                super().__init__(start)
                self._calls = 0
                self._flip_after = flip_after
                self._lock = threading.Lock()

            def __call__(self):
                with self._lock:
                    self._calls += 1
                    if self._calls == self._flip_after:
                        self.now = self.now + timedelta(seconds=2)
                    return self.now

        clock = HalfwayClock(datetime(2026, 11, 29, 23, 59, 59), flip_after=500)
        logger = _new_logger("xeh-check-threads")
        handler = _attach(
            logger, TimedPathFileHandler(os.path.join(sub, "eh-%Y%m%d.log"), now=clock)
        )
        try:
            def writer(idx):
                for i in range(250):
                    logger.info("t%d-%d", idx, i)

            threads = [threading.Thread(target=writer, args=(i,)) for i in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        finally:
            _detach(logger, handler)
        files = sorted(os.listdir(sub))
        total = sum(_count_lines(os.path.join(sub, n)) for n in files)
        if total != 1000:
            raise AssertionError("expected 1000 records, got %d in %s" % (total, files))
        if len(files) != 2:
            raise AssertionError("expected 2 files, got %s" % files)
        for name in files:
            if _count_lines(os.path.join(sub, name)) == 0:
                raise AssertionError("empty file after concurrent switch: %s" % name)

    @check("pydantic: LoggingConfig validates path templates")
    def _schema():
        from xeHentai.config_schema import LoggingConfig

        if LoggingConfig(path="log/eh-%Y%m%d.log").path != "log/eh-%Y%m%d.log":
            raise AssertionError("template mangled by schema")
        if LoggingConfig().path != "eh.log":
            raise AssertionError("default changed")
        if not _platform_rejects("eh-%q.log"):
            print("     (skipped invalid case: platform accepts %q)")
            return
        from pydantic import ValidationError

        try:
            LoggingConfig(path="eh-%q.log")
        except ValidationError:
            return
        raise AssertionError("schema accepted an invalid template")

    @check("pydantic: ConfigUpdateRequest carries log_path")
    def _models():
        from xeHentai.web.models import ConfigResponse, ConfigUpdateRequest

        req = ConfigUpdateRequest(log_path="log/eh-%Y%m%d.log")
        if req.log_path != "log/eh-%Y%m%d.log":
            raise AssertionError("log_path dropped")
        if ConfigResponse().log_path != "eh.log":
            raise AssertionError("response default missing")
        if not _platform_rejects("eh-%q.log"):
            print("     (skipped invalid case: platform accepts %q)")
            return
        from pydantic import ValidationError

        try:
            ConfigUpdateRequest(log_path="eh-%q.log")
        except ValidationError:
            return
        raise AssertionError("request accepted an invalid template")

    @check("logger: set_log_path is idempotent for the same template")
    def _idempotent():
        from xeHentai.util.logger import Logger

        path = os.path.join(workdir, "idem-%Y%m%d.log")
        lg = Logger("xeh-check-idem")
        try:
            lg.set_log_path(path)
            first = lg._file_handler
            lg.set_log_path(path)
            if lg._file_handler is not first:
                raise AssertionError("handler was recreated for an unchanged path")
            lg.info("hello")
            if _count_lines(render_log_path(path)) != 1:
                raise AssertionError("record not written")
        finally:
            lg.cleanup()

    @check("logger: invalid template keeps the previous handler")
    def _keep_on_invalid():
        from xeHentai.util.logger import Logger

        lg = Logger("xeh-check-keep")
        good = os.path.join(workdir, "keep.log")
        try:
            lg.set_log_path(good)
            handler = lg._file_handler
            lg.set_log_path("bad-%q.log")
            if lg._file_handler is not handler:
                raise AssertionError("handler replaced for an invalid template")
            lg.info("still here")
            # The refusal warning itself is logged to the same file, so assert
            # on the record rather than on an exact line count.
            with open(good, "r", encoding="utf-8") as fh:
                if "still here" not in fh.read():
                    raise AssertionError("record lost after invalid template")
        finally:
            lg.cleanup()


    @check("logger: unusable path keeps the previous handler")
    def _keep_on_oserror():
        from xeHentai.util.logger import Logger

        blocker = os.path.join(workdir, "blocker2")
        with open(blocker, "w", encoding="utf-8") as fh:
            fh.write("x")
        good = os.path.join(workdir, "keep2.log")
        lg = Logger("xeh-check-keep2")
        try:
            lg.set_log_path(good)
            handler = lg._file_handler
            # blocker2 is a file, so creating blocker2/sub/ cannot work.
            lg.set_log_path(os.path.join(blocker, "sub", "x-%Y.log"))
            if lg._file_handler is not handler:
                raise AssertionError("handler replaced for an unusable path")
            lg.info("survives")
            with open(good, "r", encoding="utf-8") as fh:
                if "survives" not in fh.read():
                    raise AssertionError("record lost after unusable path")
        finally:
            lg.cleanup()


if __name__ == "__main__":
    sys.exit(main())
