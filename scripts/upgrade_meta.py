#!/usr/bin/env python
# coding:utf-8
"""Upgrade gallery metadata in the task DB and existing zip comments.

This is an offline migration helper. Stop xeHentai before running it so the
SQLite DB and archive files cannot be changed concurrently.

What it does
------------
1. Walk every task payload in ``h.tasks.db``.
2. Set ``meta.metaVersion`` to ``CURRENT_META_VERSION`` when the task already
   has the newer gallery fields (Posted/Language/Category/Parent/rating).
3. Rewrite existing zip comments to the new header
   ``xeHentai Archiver dy-fork``; for complete DB tasks it also merges the
   newer gallery fields into the comment JSON.
4. Write tasks that still lack the newer fields to a tab-separated text file,
   so they can be re-fetched/batched later.

With ``--scan-orphans``, zip files under the download root that have no
matching task row also get the new header (header only, no DB-derived fields).

By default this is a dry run. Pass ``--apply`` to actually write changes.

Examples
--------
    python scripts/upgrade_meta.py
    python scripts/upgrade_meta.py --apply
    python scripts/upgrade_meta.py --apply --skip-zips
    python scripts/upgrade_meta.py --apply --limit 20

Back up ``h.tasks.db`` and the download directory before applying.
"""

import argparse
import glob
import json
import os
import sqlite3
import sys
import time
import zipfile
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from xeHentai.const import ARCHIVE_HEADER, CURRENT_META_VERSION
from xeHentai.util import legalpath


META_FIELDS = (
    "posted",
    "language",
    "category",
    "parent",
    "rating_count",
    "rating_average",
)
DEFAULT_DB = "h.tasks.db"
DEFAULT_CONFIG = "config.yml"
DEFAULT_MISSING = "missing_meta_tasks.txt"


def _format_eta(seconds: float) -> str:
    seconds = max(0, int(seconds))
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return "%dh %02dm" % (hours, minutes)
    if minutes:
        return "%dm %02ds" % (minutes, secs)
    return "%ds" % secs


class _Progress:
    """Simple counter/ETA progress on stderr.

    Uses a carriage-return bar on a TTY and periodic lines when output is
    redirected. stderr keeps it separate from the final stdout summary and
    zip error messages.
    """

    def __init__(self, total: int, stream=None):
        self.total = max(0, int(total))
        self.stream = stream or sys.stderr
        self.tty = bool(getattr(self.stream, "isatty", lambda: False)())
        self.interval = 1.0 if self.tty else 5.0
        self.started = time.monotonic()
        self.last_print = self.started
        self.last_current = -1

    def _line(self, current: int) -> str:
        pct = (current * 100.0 / self.total) if self.total else 100.0
        elapsed = max(time.monotonic() - self.started, 1e-9)
        rate = current / elapsed
        if current >= self.total:
            eta = "0s"
        elif rate > 0:
            eta = _format_eta((self.total - current) / rate)
        else:
            eta = "?"
        return (
            "Progress: %d/%d (%.1f%%) | %.1f/s | ETA %s"
            % (current, self.total, pct, rate, eta)
        )

    def update(self, current: int) -> None:
        if self.total <= 0:
            return
        now = time.monotonic()
        if (
            current < self.total
            and now - self.last_print < self.interval
            and current % 1000 != 0
        ):
            return
        self.last_print = now
        line = self._line(current)
        self.last_current = current
        if self.tty:
            print("\r" + line, end="", file=self.stream, flush=True)
        else:
            print(line, file=self.stream, flush=True)

    def finish(self, current: int) -> None:
        if self.total <= 0:
            return
        if self.last_current != current:
            line = self._line(current)
            if self.tty:
                print("\r" + line, end="", file=self.stream, flush=True)
            else:
                print(line, file=self.stream, flush=True)
        if self.tty:
            print(file=self.stream)


def _missing_meta_fields(meta: Dict[str, Any]) -> List[str]:
    missing = [field for field in META_FIELDS if field not in meta]
    if "posted" not in missing and meta.get("posted") is None:
        missing.append("posted")
    if "language" not in missing and not meta.get("language"):
        missing.append("language")
    if "category" not in missing and not meta.get("category"):
        missing.append("category")
    return missing


def _load_download_root(config_path: str) -> str:
    try:
        import yaml
    except ImportError as exc:
        raise SystemExit("PyYAML is required when --root is not supplied") from exc

    with open(config_path, "r", encoding="utf-8") as fh:
        config = yaml.safe_load(fh) or {}
    download = config.get("download") or {}
    root = download.get("dir")
    if not root:
        raise SystemExit("download.dir is missing from %s" % config_path)
    return os.path.abspath(os.path.expanduser(str(root)))


def _cell(value: Any) -> str:
    return str(value or "").replace("\t", " ").replace("\r", " ").replace("\n", " ")


def _find_zip(
    root: str, gid: str, meta: Dict[str, Any]
) -> Tuple[Optional[str], str]:
    """Return ``(zip_path, note)`` for a task's archive, if it exists."""
    gid = str(gid)
    id_str = gid.zfill(9) if gid.isdigit() else gid
    base_dir = os.path.join(root, id_str[:3], id_str[3:6])
    title = (
        meta.get("title")
        or meta.get("title_japanese")
        or meta.get("title_primary")
        or ""
    )
    expected = os.path.join(
        base_dir, "%s - %s.zip" % (gid, legalpath(str(title)))
    )
    if os.path.isfile(expected):
        return expected, ""

    matches = sorted(
        glob.glob(os.path.join(glob.escape(base_dir), "%s - *.zip" % gid))
    )
    if len(matches) == 1:
        return matches[0], "title differs from task meta"
    if len(matches) > 1:
        return matches[0], "multiple archives found; using first"
    return None, ""


def _read_archive_json(comment: bytes) -> Optional[Dict[str, Any]]:
    text = comment.decode("utf-8", errors="ignore")
    left = text.find("{")
    right = text.rfind("}")
    if left < 0 or right < left:
        return None
    try:
        data = json.loads(text[left : right + 1])
    except (json.JSONDecodeError, TypeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _archive_updates(meta: Dict[str, Any], version: int) -> Dict[str, Any]:
    posted = meta.get("posted")
    if isinstance(posted, datetime):
        posted = posted.isoformat()
    elif posted is not None:
        posted = str(posted)

    parent = meta.get("parent")
    parent = dict(parent) if isinstance(parent, dict) else None

    rating_average = meta.get("rating_average")
    if rating_average is not None:
        try:
            rating_average = float(rating_average)
        except (TypeError, ValueError):
            rating_average = None

    try:
        rating_count = int(meta.get("rating_count", 0) or 0)
    except (TypeError, ValueError):
        rating_count = 0

    return {
        "metaVersion": int(version),
        "posted": posted,
        "language": str(meta.get("language", "") or ""),
        "language_translated": bool(meta.get("language_translated", False)),
        "category": str(meta.get("category", "") or ""),
        "parent": parent,
        "rating_count": rating_count,
        "rating_average": rating_average,
    }


def _update_zip(
    zip_path: str, updates: Dict[str, Any], dry_run: bool
) -> Tuple[str, str]:
    """Update one zip comment. Returns ``(status, message)``."""
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            old_comment = zf.comment
    except (OSError, zipfile.BadZipFile) as exc:
        return "error", "cannot open zip: %s" % exc

    data = _read_archive_json(old_comment)
    if data is None:
        return "error", "unparseable zip comment"

    data.update(updates)
    new_comment = (
        ARCHIVE_HEADER + "\n" + json.dumps(data, ensure_ascii=False)
    ).encode("UTF-8")

    if new_comment == old_comment:
        return "unchanged", ""
    if len(new_comment) > 0xFFFF:
        return "error", "zip comment exceeds 65535 bytes"
    if dry_run:
        return "would-update", ""

    try:
        with zipfile.ZipFile(zip_path, "a") as zf:
            zf.comment = new_comment
    except (OSError, zipfile.BadZipFile, RuntimeError, UserWarning) as exc:
        return "error", "cannot write zip comment: %s" % exc
    return "updated", ""


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Upgrade task DB and archive-comment gallery metadata.",
    )
    parser.add_argument("--db", default=DEFAULT_DB, help="path to h.tasks.db")
    parser.add_argument(
        "--config",
        default=DEFAULT_CONFIG,
        help="config.yml used to find download.dir when --root is omitted",
    )
    parser.add_argument(
        "--root",
        default=None,
        help="download root directory (overrides download.dir from config)",
    )
    parser.add_argument(
        "--missing-out",
        default=DEFAULT_MISSING,
        help="write tasks missing new metadata fields to this file",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="write changes; without this flag the script only reports",
    )
    parser.add_argument(
        "--skip-zips",
        action="store_true",
        help="upgrade the DB only, without touching zip comments",
    )
    parser.add_argument(
        "--scan-orphans",
        action="store_true",
        help="also update zip comments with no matching task row (header only)",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=0,
        help="process at most this many tasks (0 = all)",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=100,
        help="SQLite rows per read/write batch (default 100)",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="print per-task zip notes and errors",
    )
    return parser.parse_args()


def main() -> int:
    args = _parse_args()
    dry_run = not args.apply

    db_path = os.path.abspath(args.db)
    if not os.path.isfile(db_path):
        raise SystemExit("task DB not found: %s" % db_path)

    root = ""
    if not args.skip_zips:
        root = (
            os.path.abspath(os.path.expanduser(args.root))
            if args.root
            else _load_download_root(args.config)
        )
        if not os.path.isdir(root):
            raise SystemExit("download root not found: %s" % root)

    missing_path = os.path.abspath(args.missing_out)
    batch_size = max(1, int(args.batch_size))
    limit = max(0, int(args.limit))

    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")

    stats = {
        "tasks": 0,
        "complete": 0,
        "missing": 0,
        "db_updated": 0,
        "invalid_payload": 0,
        "zip_updated": 0,
        "zip_would_update": 0,
        "zip_unchanged": 0,
        "zip_missing": 0,
        "zip_error": 0,
        "orphan_zip_updated": 0,
        "orphan_zip_would_update": 0,
        "orphan_zip_error": 0,
    }

    print("DB:       %s" % db_path)
    print("Root:     %s" % (root or "(not used; --skip-zips)"))
    print("Missing:  %s" % missing_path)
    print("Mode:     %s" % ("DRY RUN (pass --apply to write)" if dry_run else "APPLY"))

    print("Counting tasks...", file=sys.stderr, flush=True)
    total_tasks = int(conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0])
    if limit:
        total_tasks = min(total_tasks, limit)
    progress = _Progress(total_tasks)
    print("Total tasks to scan: %d" % total_tasks, file=sys.stderr, flush=True)

    last_rowid = 0
    stop = False
    seen_zips = set()
    with open(missing_path, "w", encoding="utf-8", newline="\n") as missing_fh:
        missing_fh.write("# gid\turl\tguid\tmissing\n")

        while not stop:
            rows = conn.execute(
                """
                SELECT rowid AS _rowid, guid, gid, url, phase_state, payload
                FROM tasks
                WHERE rowid > ?
                ORDER BY rowid
                LIMIT ?
                """,
                (last_rowid, batch_size),
            ).fetchall()
            if not rows:
                break

            for row in rows:
                last_rowid = int(row["_rowid"])
                stats["tasks"] += 1
                progress.update(stats["tasks"])

                guid = str(row["guid"] or "")
                gid = str(row["gid"] or "")
                url = str(row["url"] or "")

                try:
                    payload = json.loads(row["payload"])
                except (json.JSONDecodeError, TypeError, ValueError):
                    stats["invalid_payload"] += 1
                    missing_fh.write(
                        "%s\t%s\t%s\tinvalid_payload\n"
                        % (_cell(gid), _cell(url), _cell(guid))
                    )
                    if args.verbose:
                        print("[WARN] invalid payload: %s" % guid)
                    if limit and stats["tasks"] >= limit:
                        stop = True
                        break
                    continue

                if not isinstance(payload, dict):
                    payload = {}
                meta = payload.get("meta")
                if not isinstance(meta, dict):
                    meta = {}
                    payload["meta"] = meta

                missing_fields = _missing_meta_fields(meta)
                complete = not missing_fields
                try:
                    version = int(meta.get("metaVersion", 0) or 0)
                except (TypeError, ValueError):
                    version = 0

                if complete:
                    stats["complete"] += 1
                    if version < CURRENT_META_VERSION:
                        meta["metaVersion"] = CURRENT_META_VERSION
                        version = CURRENT_META_VERSION
                        new_payload = json.dumps(
                            payload, ensure_ascii=False, separators=(",", ":")
                        )
                        if not dry_run:
                            conn.execute(
                                "UPDATE tasks SET payload = ? WHERE guid = ?",
                                (new_payload, guid),
                            )
                        stats["db_updated"] += 1
                else:
                    stats["missing"] += 1
                    missing_fh.write(
                        "%s\t%s\t%s\t%s\n"
                        % (
                            _cell(gid),
                            _cell(url),
                            _cell(guid),
                            ",".join(missing_fields),
                        )
                    )

                if not args.skip_zips:
                    zip_path, note = _find_zip(root, gid, meta)
                    if not zip_path:
                        stats["zip_missing"] += 1
                        if args.verbose:
                            print("[NO ZIP] %s (%s)" % (gid, note or "not found"))
                    else:
                        seen_zips.add(os.path.normcase(os.path.abspath(zip_path)))
                        updates = (
                            _archive_updates(meta, version) if complete else {}
                        )
                        status, message = _update_zip(
                            zip_path, updates, dry_run
                        )
                        if status == "updated":
                            stats["zip_updated"] += 1
                        elif status == "would-update":
                            stats["zip_would_update"] += 1
                        elif status == "unchanged":
                            stats["zip_unchanged"] += 1
                        else:
                            stats["zip_error"] += 1
                            print("[ZIP ERROR] %s: %s" % (zip_path, message))
                        if args.verbose and note:
                            print("[ZIP NOTE] %s: %s" % (zip_path, note))

                if limit and stats["tasks"] >= limit:
                    stop = True
                    break

            if not dry_run:
                conn.commit()

        if not dry_run:
            conn.commit()

    progress.finish(stats["tasks"])

    if args.scan_orphans and not args.skip_zips:
        for dirpath, _dirnames, filenames in os.walk(root):
            for name in filenames:
                if not name.lower().endswith(".zip"):
                    continue
                zip_path = os.path.join(dirpath, name)
                key = os.path.normcase(os.path.abspath(zip_path))
                if key in seen_zips:
                    continue
                status, message = _update_zip(zip_path, {}, dry_run)
                if status == "updated":
                    stats["orphan_zip_updated"] += 1
                elif status == "would-update":
                    stats["orphan_zip_would_update"] += 1
                elif status == "error":
                    stats["orphan_zip_error"] += 1
                    print("[ORPHAN ZIP ERROR] %s: %s" % (zip_path, message))

    conn.close()

    print("")
    print("Tasks scanned:       %d" % stats["tasks"])
    print("Complete metadata:   %d" % stats["complete"])
    print("Missing metadata:    %d" % stats["missing"])
    print("Invalid payloads:    %d" % stats["invalid_payload"])
    print("DB payloads updated: %d" % stats["db_updated"])
    if not args.skip_zips:
        print("Zips updated:        %d" % stats["zip_updated"])
        print("Zips would update:   %d" % stats["zip_would_update"])
        print("Zips unchanged:      %d" % stats["zip_unchanged"])
        print("Zips not found:      %d" % stats["zip_missing"])
        print("Zip errors:          %d" % stats["zip_error"])
        if args.scan_orphans:
            print(
                "Orphan zips updated: %d"
                % stats["orphan_zip_updated"]
            )
            print(
                "Orphan zips would:   %d"
                % stats["orphan_zip_would_update"]
            )
            print(
                "Orphan zip errors:   %d"
                % stats["orphan_zip_error"]
            )
    print("Missing list:        %s" % missing_path)

    if dry_run:
        print("")
        print("DRY RUN: no DB or zip files were changed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
