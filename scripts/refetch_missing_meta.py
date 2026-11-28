#!/usr/bin/env python
# coding:utf-8
"""Re-fetch metadata for tasks listed in missing_meta_tasks.txt.

The file produced by ``scripts/upgrade_meta.py`` is tab-separated:

    # gid    url    guid    missing
    123456   https://...    abcdef12    posted,language,...

This script reads the GUID column and submits batches to the bulk API:

    POST /api/tasks/refetch_meta
    {"guids": ["...", ...]}

The endpoint queues work on the shared meta queue and returns 202 immediately.
Default batch size is 1000. Run the service first; this script only queues
requests, it does not wait for every gallery page to finish downloading.

Examples:
    python scripts/refetch_missing_meta.py
    python scripts/refetch_missing_meta.py --batch-size 1000
    python scripts/refetch_missing_meta.py --api-base http://127.0.0.1:8010
    python scripts/refetch_missing_meta.py --start 2000 --limit 5000
"""

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from typing import List, Tuple


DEFAULT_INPUT = "missing_meta_tasks.txt"
DEFAULT_API_BASE = "http://127.0.0.1:8010"
DEFAULT_BATCH_SIZE = 1000


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Queue metadata refetches for missing-meta tasks.",
    )
    parser.add_argument(
        "--input",
        default=DEFAULT_INPUT,
        help="TSV produced by upgrade_meta.py (default: %s)" % DEFAULT_INPUT,
    )
    parser.add_argument(
        "--api-base",
        default=DEFAULT_API_BASE,
        help="xeHentai API base URL (default: %s)" % DEFAULT_API_BASE,
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=DEFAULT_BATCH_SIZE,
        help="GUIDs per API request, 1..1000 (default: %d)"
        % DEFAULT_BATCH_SIZE,
    )
    parser.add_argument(
        "--start",
        type=int,
        default=0,
        help="skip the first N unique GUIDs",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=0,
        help="submit at most N unique GUIDs (0 = all)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=30.0,
        help="per-request HTTP timeout in seconds (default: 30)",
    )
    parser.add_argument(
        "--sleep",
        type=float,
        default=0.0,
        help="seconds to sleep between batches (default: 0)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="parse the file and print batches without calling the API",
    )
    parser.add_argument(
        "--continue-on-error",
        action="store_true",
        help="keep submitting later batches after an HTTP error",
    )
    return parser.parse_args()


def _read_guids(path: str) -> Tuple[List[str], int]:
    """Return unique GUIDs from column 3 of the TSV, plus skipped line count."""
    guids: List[str] = []
    seen = set()
    skipped = 0
    with open(path, "r", encoding="utf-8-sig") as fh:
        for line_number, line in enumerate(fh, 1):
            line = line.rstrip("\r\n")
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            parts = line.split("\t")
            if len(parts) < 3:
                skipped += 1
                print(
                    "[WARN] line %d has no GUID column: %s"
                    % (line_number, line[:120])
                )
                continue
            guid = parts[2].strip()
            if not guid:
                skipped += 1
                print("[WARN] line %d has an empty GUID" % line_number)
                continue
            if guid in seen:
                continue
            seen.add(guid)
            guids.append(guid)
    return guids, skipped


def _post_batch(api_base: str, guids: List[str], timeout: float) -> dict:
    url = api_base.rstrip("/") + "/api/tasks/refetch_meta"
    payload = json.dumps({"guids": guids}).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read().decode("utf-8", errors="replace")
            return json.loads(body)
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(
            "HTTP %s from %s: %s" % (exc.code, url, body[:500])
        ) from exc
    except urllib.error.URLError as exc:
        raise RuntimeError("cannot reach %s: %s" % (url, exc)) from exc
    except (json.JSONDecodeError, ValueError) as exc:
        raise RuntimeError("invalid JSON from %s: %s" % (url, exc)) from exc


def main() -> int:
    args = _parse_args()
    if not 1 <= args.batch_size <= 1000:
        print("--batch-size must be between 1 and 1000", file=sys.stderr)
        return 2
    if args.start < 0 or args.limit < 0:
        print("--start and --limit must be >= 0", file=sys.stderr)
        return 2

    try:
        guids, skipped = _read_guids(args.input)
    except OSError as exc:
        print("cannot read %s: %s" % (args.input, exc), file=sys.stderr)
        return 2

    guids = guids[args.start :]
    if args.limit:
        guids = guids[: args.limit]

    if not guids:
        print("No GUIDs to submit (skipped lines: %d)." % skipped)
        return 0

    batches = [
        guids[i : i + args.batch_size]
        for i in range(0, len(guids), args.batch_size)
    ]
    print(
        "Input:  %s\n"
        "API:    %s\n"
        "GUIDs:  %d (skipped lines: %d)\n"
        "Batch:  %d -> %d request(s)"
        % (
            args.input,
            args.api_base,
            len(guids),
            skipped,
            args.batch_size,
            len(batches),
        )
    )

    if args.dry_run:
        for index, batch in enumerate(batches, 1):
            print(
                "[DRY] batch %d/%d: %d GUIDs"
                % (index, len(batches), len(batch))
            )
        return 0

    total_queued = 0
    total_not_found = 0
    total_busy = 0
    total_failed = 0

    for index, batch in enumerate(batches, 1):
        try:
            result = _post_batch(args.api_base, batch, args.timeout)
        except RuntimeError as exc:
            print("[ERROR] batch %d/%d: %s" % (index, len(batches), exc))
            if not args.continue_on_error:
                print("Stopped at batch %d." % index)
                return 1
            continue

        queued = int(result.get("queued", 0) or 0)
        not_found = result.get("not_found") or []
        busy = result.get("busy") or []
        failed = result.get("failed") or []
        total_queued += queued
        total_not_found += len(not_found)
        total_busy += len(busy)
        total_failed += len(failed)
        print(
            "[BATCH %d/%d] queued=%d not_found=%d busy=%d failed=%d"
            % (
                index,
                len(batches),
                queued,
                len(not_found),
                len(busy),
                len(failed),
            )
        )
        sys.stdout.flush()

        if args.sleep > 0 and index < len(batches):
            time.sleep(args.sleep)

    print(
        "Done: queued=%d not_found=%d busy=%d failed=%d"
        % (total_queued, total_not_found, total_busy, total_failed)
    )
    if total_busy or total_failed or total_not_found:
        print(
            "Some tasks were not queued; they may be running, deleted, or "
            "need to be retried later."
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
