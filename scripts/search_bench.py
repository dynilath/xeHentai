#!/usr/bin/env python
# coding:utf-8
"""A/B and latency bench for the tag-search execution plans.

The implementation under test is ``session_store._execute_task_query``.  It is
checked against a reference built exactly like the old query - one AND-ed
predicate per search term, expressed with uncorrelated ``IN`` subqueries on
guids/rowids - which keeps the original semantics while making the comparison
affordable.  For small result sets the reference is compared row by row (two
pages); for large sets the comparison falls back to cheap invariants (an
independent count plus per-row membership), because the row-by-row reference
would take tens of seconds per case.

Plans are asserted from the SQL the implementation really executed (captured
with ``set_trace_callback``), so no SQL is duplicated in this script.

The database is opened read-only + immutable: the bench reads a snapshot and
cannot touch the live file (the WAL is ignored on purpose, so both sides of
every comparison see the same snapshot).  That also means a checkpoint running
on the owning process can tear the snapshot: the bench retries a case on a
fresh connection when SQLite reports a malformed image, and says so.  For a
guaranteed-stable run, point ``--db`` at a copy taken while the app is stopped.

    python scripts/search_bench.py --db h.tasks.db --log eh.log
"""

import argparse
import os
import re
import sqlite3
import sys
import time
from typing import Any, List, Optional, Sequence, Tuple

_SRC = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from xeHentai import session_store as ss  # noqa: E402

_LIGHT = 'guid, gid, url, phase_state, title, total'

# Row-by-row comparison is only affordable below this many hits; above it the
# bench verifies counts and membership instead.
_REF_ROW_LIMIT = 5000

# Cases added on top of the log corpus; each one exercises a different shape.
_SYNTHETIC = [
    'cosplayer:this tag does not exist at all',   # empty hit set
    'category:manga',                             # category filter
    'category:',                                  # category prefix
    'group:',                                     # namespace prefix
    'big breasts',                                # bare tag, dense, tag ∪ FTS
    'language:chinese language:translated',       # two structured terms (AND)
    'female:big breasts male:',                   # exact tag + namespace prefix
    '"artist:korean name"',                       # quoted → free text, with ':'
    'nekopara',                                   # title-only word
]


def _ro_uri(path: str) -> str:
    full = os.path.abspath(path).replace('\\', '/')
    if full.startswith('//'):
        return 'file://' + full + '?mode=ro&immutable=1'
    return 'file:///' + full.lstrip('/') + '?mode=ro&immutable=1'


def _open(uri: str) -> sqlite3.Connection:
    conn = sqlite3.connect(uri, uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA temp_store=MEMORY')
    return conn


def _corpus(log_path: Optional[str], extra: Sequence[str]) -> List[str]:
    seen: List[str] = []
    if log_path and os.path.isfile(log_path):
        pattern = re.compile(r'query_tasks .*? q=(.+?) order=')
        with open(log_path, 'r', encoding='utf-8', errors='replace') as fh:
            for line in fh:
                if 'query_tasks' not in line:
                    continue
                match = pattern.search(line)
                if not match:
                    continue
                value = match.group(1).strip()
                if not value or value == 'None' or value in seen:
                    continue
                seen.append(value)
    for value in extra:
        if value not in seen:
            seen.append(value)
    return seen


def _predicates(conn: sqlite3.Connection, q: str) -> Tuple[List[str], List[Any]]:
    """One AND-ed predicate per term, in the old (uncorrelated) formulation."""
    free_terms, tag_filters = ss._parse_search_query(q)
    where: List[str] = []
    params: List[Any] = []
    for term in free_terms:
        where.append(
            '(guid IN (SELECT guid FROM task_tags WHERE tag = ?) '
            'OR rowid IN (SELECT rowid FROM tasks_fts WHERE tasks_fts MATCH ?))'
        )
        params.extend([term, ss._fts_match_query(term)])
    for ns, val in tag_filters:
        if ns.lower() == 'category':
            val = val.lower()
            if val:
                where.append('guid IN (SELECT guid FROM task_tags WHERE tag = ?)')
                params.append('category:%s' % val)
            else:
                where.append('guid IN (SELECT guid FROM task_tags WHERE tag LIKE ?)')
                params.append('category:%')
        elif val:
            where.append('guid IN (SELECT guid FROM task_tags WHERE tag = ?)')
            params.append(ss._exact_tag_value(ns, val))
        else:
            where.append('guid IN (SELECT guid FROM task_tags WHERE tag LIKE ?)')
            params.append('%s:%%' % ns)
    return where, params


def _reference(conn: sqlite3.Connection, q: str, order_by: str, order_dir: str,
               limit: int, offset: int) -> Tuple[int, List[str], float]:
    where, params = _predicates(conn, q)
    where_clause = (' WHERE ' + ' AND '.join(where)) if where else ''
    direction = 'DESC' if str(order_dir).upper() == 'DESC' else 'ASC'
    order_col = ss._ORDER_BY_WHITELIST.get(order_by, 'updated_at')
    started = time.perf_counter()
    total = int(conn.execute('SELECT COUNT(*) FROM tasks%s' % where_clause, params).fetchone()[0])
    rows = conn.execute(
        'SELECT %s FROM tasks%s ORDER BY %s %s LIMIT ? OFFSET ?'
        % (_LIGHT, where_clause, order_col, direction),
        list(params) + [limit, offset],
    ).fetchall()
    elapsed = (time.perf_counter() - started) * 1000.0
    return total, [str(r['guid']) for r in rows], elapsed


def _independent_count(conn: sqlite3.Connection, q: str) -> Optional[Tuple[int, int]]:
    """Cheap (low, high) bound on the hit count, independent of the new plan.

    A single exact tag has an exact answer in ``task_tags``; a single free-text
    term is bounded by its tag count and by tag count + FTS count (the union can
    be smaller, never bigger).
    """
    free_terms, tag_filters = ss._parse_search_query(q)
    if free_terms and not tag_filters and len(free_terms) == 1:
        term = free_terms[0]
        tag_n = ss._search_tag_count(conn, term)
        fts_n = int(conn.execute(
            'SELECT COUNT(*) FROM tasks_fts WHERE tasks_fts MATCH ?',
            (ss._fts_match_query(term),),
        ).fetchone()[0])
        return tag_n, tag_n + fts_n
    if tag_filters and not free_terms and len(tag_filters) == 1:
        ns, val = tag_filters[0]
        if val:
            n = ss._search_tag_count(conn, ss._exact_tag_value(ns, val))
        else:
            low, high = ss._prefix_range(ss._prefix_tag_value(ns))
            n = ss._search_tag_prefix_count(conn, low, high)
        return n, n
    return None


def _row_matches(conn: sqlite3.Connection, guid: str, q: str) -> bool:
    """True when *guid* satisfies every search term (per-row membership check)."""
    free_terms, tag_filters = ss._parse_search_query(q)
    for term in free_terms:
        hit = conn.execute(
            'SELECT 1 FROM task_tags WHERE guid = ? AND tag = ?', (guid, term)
        ).fetchone()
        if not hit:
            hit = conn.execute(
                'SELECT 1 FROM tasks t WHERE t.guid = ? AND t.rowid IN '
                '(SELECT rowid FROM tasks_fts WHERE tasks_fts MATCH ?)',
                (guid, ss._fts_match_query(term)),
            ).fetchone()
        if not hit:
            return False
    for ns, val in tag_filters:
        if ns.lower() == 'category':
            val = val.lower()
            pattern = ('category:%s' % val) if val else 'category:%'
        else:
            pattern = ss._exact_tag_value(ns, val) if val else '%s:%%' % ns
        op = '=' if val else 'LIKE'
        hit = conn.execute(
            'SELECT 1 FROM task_tags WHERE guid = ? AND tag %s ?' % op, (guid, pattern)
        ).fetchone()
        if not hit:
            return False
    return True


def _new_plan(conn: sqlite3.Connection, q: str, order_by: str, order_dir: str,
              limit: int, offset: int) -> Tuple[int, List[str], str, int, float, List[str]]:
    """Run the implementation under test, capturing the SQL it executed."""
    free_terms, tag_filters = ss._parse_search_query(q)
    direction = 'DESC' if str(order_dir).upper() == 'DESC' else 'ASC'
    order_col = ss._ORDER_BY_WHITELIST.get(order_by, 'updated_at')
    traces: List[str] = []
    conn.set_trace_callback(traces.append)
    started = time.perf_counter()
    try:
        total, rows, plan, hits = ss._execute_task_query(
            conn,
            free_terms=free_terms,
            tag_filters=tag_filters,
            where=[],
            params=[],
            order_col=order_col,
            order_by=order_by,
            order_dir=direction,
            limit=limit,
            offset=offset,
        )
    finally:
        conn.set_trace_callback(None)
    elapsed = (time.perf_counter() - started) * 1000.0
    guids = [str(r['guid']) for r in rows]
    return int(total), guids, plan, int(hits), elapsed, traces


def _row_sql(traces: Sequence[str]) -> Optional[str]:
    for sql in reversed(traces):
        if sql.lstrip().startswith('SELECT guid, gid'):
            return sql
    return None


def _plan_text(conn: sqlite3.Connection, sql: str) -> str:
    return ' | '.join(str(r[3]) for r in conn.execute('EXPLAIN QUERY PLAN ' + sql))


def _check_plan(plan: str, sql: str, plan_text: str) -> Optional[str]:
    """Return an error message when the executed plan does not match the intent."""
    if plan == 'set':
        if 'EXISTS' in sql.upper():
            return 'set plan still uses a correlated EXISTS'
        if 'SEARCH qset USING INTEGER PRIMARY KEY' not in plan_text:
            return 'set plan does not probe the temp set: %s' % plan_text
    elif plan == 'tag_exists':
        if 'SEARCH task_tags USING PRIMARY KEY' not in plan_text:
            return 'tag_exists plan does not probe task_tags: %s' % plan_text
    return None


def _bucket(hits: int) -> str:
    if hits == 0:
        return '0'
    if hits < 100:
        return '1-99'
    if hits < 1_000:
        return '100-999'
    if hits < 10_000:
        return '1k-10k'
    if hits < 50_000:
        return '10k-50k'
    return '50k+'


def _is_torn_snapshot(ex: BaseException) -> bool:
    """True for the errors a torn read of a live WAL database produces."""
    text = str(ex).lower()
    return 'malformed' in text or 'disk i/o error' in text or 'not a database' in text


def _case(conn: sqlite3.Connection, q: str, limit: int, skip_reference: bool):
    """Run one corpus case; returns ``(record, errors)``."""
    total_new, guids_new, plan, hits, elapsed_new, traces = _new_plan(
        conn, q, 'gid', 'DESC', limit, 0
    )
    errors: List[str] = []
    sql = _row_sql(traces)
    if sql:
        err = _check_plan(plan, sql, _plan_text(conn, sql))
        if err:
            errors.append('%r: %s' % (q, err))

    ref_ms = 0.0
    verdict = 'skip'
    if not skip_reference:
        if hits == 0:
            verdict = 'empty ok' if total_new == 0 else 'EMPTY DIFF'
            if total_new != 0:
                errors.append('%r: expected an empty hit set, got %d' % (q, total_new))
        elif total_new <= _REF_ROW_LIMIT:
            total_ref, guids_ref, ref_ms = _reference(conn, q, 'gid', 'DESC', limit, 0)
            ok = (total_new, guids_new) == (total_ref, guids_ref)
            if ok and total_new > limit:
                total_ref2, guids_ref2, _ = _reference(conn, q, 'gid', 'DESC', limit, limit)
                total_new2, guids_new2, _, _, _, _ = _new_plan(
                    conn, q, 'gid', 'DESC', limit, limit
                )
                ok = (total_new2, guids_new2) == (total_ref2, guids_ref2)
            verdict = 'rows ok' if ok else 'ROWS DIFF'
            if not ok:
                errors.append(
                    '%r: mismatch new=(%d, %r) ref=(%d, %r)'
                    % (q, total_new, guids_new[:3], total_ref, guids_ref[:3])
                )
        else:
            bounds = _independent_count(conn, q)
            bad = [g for g in guids_new if not _row_matches(conn, g, q)]
            if bad:
                errors.append('%r: rows do not carry the term: %r' % (q, bad[:3]))
            if bounds is not None:
                low, high = bounds
                ok = low <= total_new <= high
                verdict = 'bounds ok' if ok else 'BOUNDS DIFF'
                if not ok:
                    errors.append(
                        '%r: total=%d outside [%d, %d]' % (q, total_new, low, high)
                    )
            else:
                verdict = 'members ok' if not bad else 'MEMBERS DIFF'
    return (total_new, plan, hits, elapsed_new, ref_ms, verdict), errors


def main() -> int:
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', default='h.tasks.db', help='path to h.tasks.db')
    parser.add_argument('--log', default='eh.log', help='log file to mine queries from')
    parser.add_argument('--limit', type=int, default=20, help='page size for the comparison')
    parser.add_argument('--max-cases', type=int, default=0, help='cap the corpus (0 = all)')
    parser.add_argument('--skip-reference', action='store_true',
                        help='timing only; skip the reference comparison')
    parser.add_argument('--retries', type=int, default=3,
                        help='retries per case when a checkpoint tears the snapshot')
    args = parser.parse_args()

    if not os.path.isfile(args.db):
        print('database not found: %s' % args.db, file=sys.stderr)
        return 2

    uri = _ro_uri(args.db)
    conn = _open(uri)
    corpus = _corpus(args.log, _SYNTHETIC)
    if args.max_cases:
        corpus = corpus[: args.max_cases]
    print('db      : %s' % uri)
    print('cases   : %d (limit=%d)' % (len(corpus), args.limit))
    print('')

    buckets: dict = {}
    failures: List[str] = []
    torn = 0
    worst = (0.0, '')
    started_all = time.perf_counter()

    header = '%-46s %6s %-10s %9s %9s %-10s' % ('query', 'hits', 'plan', 'new', 'ref', 'check')
    print(header)
    print('-' * len(header))
    attempts = max(1, args.retries)
    for q in corpus:
        record = None
        errors: List[str] = []
        for attempt in range(attempts):
            try:
                record, errors = _case(conn, q, args.limit, args.skip_reference)
                break
            except sqlite3.DatabaseError as ex:
                if not _is_torn_snapshot(ex) or attempt == attempts - 1:
                    record, errors = None, ['%r: %s' % (q, ex)]
                    break
                # A checkpoint on the owning process tore this snapshot; a new
                # connection starts from a new one.
                torn += 1
                conn.close()
                conn = _open(uri)
        if record is None:
            failures.extend(errors)
            print('%-46s %6s %-10s %s' % (q[:46], '-', '-', errors[0][:48]))
            continue
        total_new, plan, hits, elapsed_new, ref_ms, verdict = record
        failures.extend(errors)
        if elapsed_new > worst[0]:
            worst = (elapsed_new, q)
        buckets.setdefault(_bucket(hits), []).append(elapsed_new)
        print('%-46s %6d %-10s %8.1f %8.1f %s'
              % (q[:46], total_new, plan, elapsed_new, ref_ms, verdict))

    conn.close()

    print('')
    print('latency by hit size (first run, cold-ish process):')
    for name in ('0', '1-99', '100-999', '1k-10k', '10k-50k', '50k+'):
        values = buckets.get(name)
        if not values:
            continue
        values.sort()
        print('  %-9s n=%-3d min=%7.1f  median=%7.1f  max=%7.1f ms'
              % (name, len(values), values[0], values[len(values) // 2], values[-1]))
    print('  worst   %.1f ms  %r' % worst)
    print('  total wall time %.1f s' % (time.perf_counter() - started_all))
    if torn:
        print('  snapshot retries: %d (checkpoint racing the read-only reader)' % torn)

    if failures:
        print('')
        print('%d failure(s):' % len(failures))
        for line in failures[:20]:
            print('  ' + line)
        return 1
    print('')
    print('all cases agree with the reference or its bounds; plans match the intent')
    return 0


if __name__ == '__main__':
    sys.exit(main())
