#!/usr/bin/env python
# coding:utf-8

import json
import logging
import os
import sqlite3
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

_log = logging.getLogger('xeHentai.session_store')

from .const import TASK_STATE_FINISHED, TASK_STATE_PAUSED, TASK_STATE_WAITING

TASKS_FILE = 'h.tasks.json'
TASKS_DB_FILE = 'h.tasks.db'
COOKIES_FILE = 'h.cookies.json'
LEGACY_SESSION_FILE = 'h.json'

SQL_SCHEMA = '''
CREATE TABLE IF NOT EXISTS tasks (
    guid TEXT PRIMARY KEY,
    gid TEXT NOT NULL UNIQUE,
    url TEXT NOT NULL,
    phase_state INTEGER NOT NULL,
    title TEXT,
    total INTEGER,
    payload TEXT NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_tasks_phase_state ON tasks(phase_state);
CREATE INDEX IF NOT EXISTS idx_tasks_updated_at ON tasks(updated_at);
CREATE INDEX IF NOT EXISTS idx_tasks_state_updated ON tasks(phase_state, updated_at);
-- Expression index matching the gid ORDER BY (CAST(NULLIF(gid,'') AS INTEGER))
-- so the default /tasks sort scans the index instead of a full table sort.
CREATE INDEX IF NOT EXISTS idx_tasks_gid_num ON tasks((CAST(NULLIF(gid, '') AS INTEGER)));

CREATE TABLE IF NOT EXISTS task_tags (
    guid TEXT NOT NULL,
    tag  TEXT NOT NULL,
    PRIMARY KEY (guid, tag)
) WITHOUT ROWID;

CREATE INDEX IF NOT EXISTS idx_task_tags_tag ON task_tags(tag);

CREATE VIRTUAL TABLE IF NOT EXISTS tasks_fts USING fts5(
    title,
    content='',
    contentless_delete=1,
    tokenize='trigram',
    detail='full'
);

CREATE TABLE IF NOT EXISTS subscriptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    gid TEXT NOT NULL UNIQUE,
    url TEXT NOT NULL,
    sethash TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    last_check_at INTEGER,
    next_check_at INTEGER NOT NULL DEFAULT 0,
    last_status TEXT NOT NULL DEFAULT '',
    last_error TEXT NOT NULL DEFAULT '',
    last_new_version_url TEXT NOT NULL DEFAULT '',
    version_count INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_subscriptions_next_check ON subscriptions(next_check_at);
'''

_TASKS_CACHE: Dict[str, Dict[str, Any]] = {}
_schema_lock = threading.Lock()
_schema_ensured = False

# Reused connections, one per (thread, db_path). Opening a connection runs
# PRAGMA journal_mode=WAL, which costs tens to hundreds of milliseconds on a
# network-backed DB and dominated the per-request cost of the image endpoint.
# SQLite connections are not safe to share across threads, so each thread
# keeps its own.
_conn_local = threading.local()


def _ensure_schema_once(db_path: str = TASKS_DB_FILE) -> None:
    """Run schema migration once per process lifetime (thread-safe)."""
    global _schema_ensured
    if _schema_ensured:
        return
    with _schema_lock:
        if _schema_ensured:
            return
        _ensure_schema(db_path)
        _schema_ensured = True


def _new_connection(db_path: str = TASKS_DB_FILE) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA journal_mode=WAL')
    conn.execute('PRAGMA synchronous=NORMAL')
    conn.execute('PRAGMA busy_timeout=5000')
    # Search materialises its hit set in a temp table and may sort a few
    # thousand rows; keeping that in memory removes the temp-file round trips.
    conn.execute('PRAGMA temp_store=MEMORY')
    return conn


class _PooledConnection:
    """Proxy that keeps the underlying connection alive across close() calls.

    Every caller in this module follows the pattern::

        conn = _connect(db_path)
        try:
            ...
        finally:
            conn.close()

    Reopening per call dominates the cost on a network-backed database, so
    close() here discards any uncommitted work and returns the connection to
    this thread's pool instead of tearing it down. That keeps all existing
    call sites correct without changing them.

    Do not hold one of these across an await point, and do not use it from a
    different thread than the one it came from.
    """

    __slots__ = ('_conn', '_db_path', '_pool')

    def __init__(self, conn: sqlite3.Connection, db_path: str, pool: Dict[str, sqlite3.Connection]):
        self._conn = conn
        self._db_path = db_path
        self._pool = pool

    def close(self) -> None:
        # Closing a raw sqlite3 connection discards uncommitted changes, so
        # roll back to match that. Callers that must persist use `with conn:`
        # or call commit() explicitly; neither is affected.
        try:
            self._conn.rollback()
        except sqlite3.Error:
            pass
        self._pool[self._db_path] = self._conn

    def __getattr__(self, name):
        return getattr(self._conn, name)

    def __setattr__(self, name, value):
        if name in _PooledConnection.__slots__:
            object.__setattr__(self, name, value)
        else:
            setattr(self._conn, name, value)

    def __enter__(self):
        self._conn.__enter__()
        return self

    def __exit__(self, *exc_info):
        return self._conn.__exit__(*exc_info)


def _connect(db_path: str = TASKS_DB_FILE) -> sqlite3.Connection:
    """Return a pooled connection to db_path, opening one on first use.

    The returned proxy's close() returns it to the pool rather than closing
    it, so the usual try/finally idiom stays cheap. Do not hold one of these
    across an await point.
    """
    pool = getattr(_conn_local, 'pool', None)
    if pool is None:
        pool = {}
        _conn_local.pool = pool
    raw = pool.pop(db_path, None)
    if raw is None:
        raw = _new_connection(db_path)
    return _PooledConnection(raw, db_path, pool)


def close_thread_connection(db_path: Optional[str] = None) -> None:
    """Close this thread's pooled connection(s).

    Pooled connections normally live as long as their thread; this exists for
    tests and for retiring a worker.
    """
    pool = getattr(_conn_local, 'pool', None)
    if not pool:
        return
    paths = list(pool) if db_path is None else [db_path]
    for path in paths:
        raw = pool.pop(path, None)
        if raw is not None:
            try:
                raw.close()
            except sqlite3.Error:
                pass


def _ensure_schema(db_path: str = TASKS_DB_FILE) -> None:
    conn = _connect(db_path)
    try:
        conn.executescript(SQL_SCHEMA)

        cols = [
            str(row['name'])
            for row in conn.execute("PRAGMA table_info(tasks)").fetchall()
        ]
        if 'top_status' in cols:
            conn.execute('ALTER TABLE tasks RENAME TO tasks_old')
            conn.executescript(SQL_SCHEMA)
            conn.execute(
                '''
                INSERT OR REPLACE INTO tasks (guid, gid, url, phase_state, payload, updated_at)
                SELECT guid, gid, url, phase_state, payload, updated_at
                FROM tasks_old
                '''
            )
            conn.execute('DROP TABLE tasks_old')
            cols = [
                str(row['name'])
                for row in conn.execute("PRAGMA table_info(tasks)").fetchall()
            ]

        # Additive migration: promote title/total to top-level columns for
        # lightweight listing queries that avoid parsing the payload JSON.
        if 'title' not in cols:
            conn.execute('ALTER TABLE tasks ADD COLUMN title TEXT')
        if 'total' not in cols:
            conn.execute('ALTER TABLE tasks ADD COLUMN total INTEGER')
        # One-time backfill from existing payload JSON. Guarded by IS NULL so
        # re-runs are cheap; idempotent across restarts.
        conn.execute(
            '''
            UPDATE tasks
            SET title = json_extract(payload, '$.meta.title'),
                total = CAST(json_extract(payload, '$.meta.total') AS INTEGER)
            WHERE title IS NULL
            '''
        )

        # Tag normalization: one-time backfill from payload JSON.
        row = conn.execute('SELECT COUNT(*) FROM task_tags').fetchone()
        if row[0] == 0:
            conn.execute(
                '''
                INSERT OR IGNORE INTO task_tags (guid, tag)
                SELECT tasks.guid, j.value
                FROM tasks, json_each(json_extract(tasks.payload, '$.meta.tags')) AS j
                WHERE json_extract(tasks.payload, '$.meta.tags') IS NOT NULL
                '''
            )

        # Backfill bare tag values (text after ':') for tags that have a
        # namespace prefix.  Idempotent via INSERT OR IGNORE.
        conn.execute(
            '''
            INSERT OR IGNORE INTO task_tags (guid, tag)
            SELECT guid,
                   LTRIM(SUBSTR(tag, INSTR(tag, ':') + 1))
            FROM task_tags
            WHERE INSTR(tag, ':') > 0
              AND LTRIM(SUBSTR(tag, INSTR(tag, ':') + 1)) != ''
              AND tag NOT LIKE 'category:%'
            '''
        )

        # Gallery category is searchable as the synthetic tag
        # ``category:<lowercase value>``.  Backfill it for existing payloads.
        conn.execute(
            '''
            INSERT OR IGNORE INTO task_tags (guid, tag)
            SELECT guid,
                   'category:' || LOWER(TRIM(json_extract(payload, '$.meta.category')))
            FROM tasks
            WHERE json_extract(payload, '$.meta.category') IS NOT NULL
              AND TRIM(json_extract(payload, '$.meta.category')) != ''
            '''
        )

        # Backfill tasks_fts from the tasks table so existing rows are
        # searchable.  Idempotent: skips if FTS already populated.
        fts_cnt = conn.execute('SELECT COUNT(*) FROM tasks_fts').fetchone()[0]
        if fts_cnt == 0:
            conn.execute(
                '''
                INSERT INTO tasks_fts(rowid, title)
                SELECT rowid, title FROM tasks WHERE title IS NOT NULL
                '''
            )

        conn.commit()
    finally:
        conn.close()


def _bare_tag_value(tag: str) -> Optional[str]:
    """Extract the value part of a namespace:value tag for exact-match lookups.

    Returns the substring after the first ':', or None if the tag has no ':'
    and should not produce a separate bare-value row.
    """
    colon = tag.find(':')
    if colon >= 0:
        after = tag[colon + 1:]
        return after.strip() if after.strip() else None
    return None


def _sync_task_tags(conn: sqlite3.Connection, guid: str, payload: Dict[str, Any]) -> None:
    """Synchronize task_tags rows from a task payload dict (within a transaction).

    For each namespace:value tag, both the full tag AND the bare value
    (text after ':') are stored.  This enables the hybrid search path:
      - tag = 'namespace:value' → exact namespace:value filter
      - tag = 'value'          → exact value match from free-text terms
    """
    conn.execute('DELETE FROM task_tags WHERE guid = ?', (str(guid),))
    meta = payload.get('meta')
    if isinstance(meta, dict):
        tags = meta.get('tags', [])
        if tags:
            rows = [(str(guid), str(t)) for t in tags]
            # Also insert bare values for tags that have a namespace prefix.
            for t in tags:
                bv = _bare_tag_value(str(t))
                if bv is not None:
                    rows.append((str(guid), bv))
            conn.executemany(
                'INSERT OR IGNORE INTO task_tags (guid, tag) VALUES (?, ?)',
                rows,
            )

        category = str(meta.get('category', '') or '').strip()
        if category:
            conn.execute(
                'INSERT OR IGNORE INTO task_tags (guid, tag) VALUES (?, ?)',
                (str(guid), 'category:%s' % category.lower()),
            )


def _coerce_payload_dict(payload: Any) -> Dict[str, Any]:
    return payload if isinstance(payload, dict) else {}


def _extract_task_row(task_payload: Dict[str, Any], fallback_guid: str) -> Dict[str, Any]:
    payload = _coerce_payload_dict(task_payload)
    guid = str(payload.get('guid', fallback_guid) or fallback_guid)
    gid = str(payload.get('gid', '') or '')
    url = str(payload.get('url', '') or '')
    phase_state = int(payload.get('state', TASK_STATE_WAITING) or TASK_STATE_WAITING)
    _meta = payload.get('meta')
    meta = _meta if isinstance(_meta, dict) else {}
    title = str(meta.get('title', '') or '')
    total = int(meta.get('total', 0) or 0)
    payload['guid'] = guid
    payload['gid'] = gid
    payload['url'] = url
    payload['state'] = phase_state
    return {
        'guid': guid,
        'gid': gid,
        'url': url,
        'phase_state': phase_state,
        'title': title,
        'total': total,
        'payload': json.dumps(payload, ensure_ascii=False),
    }


def _save_tasks_sqlite(tasks: Dict[str, Any], db_path: str = TASKS_DB_FILE) -> None:
    _ensure_schema_once(db_path)
    conn = _connect(db_path)
    now_ts = int(time.time())
    try:
        cached = _TASKS_CACHE.get(db_path)
        if cached is None:
            cached = _load_tasks_sqlite(db_path)

        to_delete = [guid for guid in cached.keys() if guid not in tasks]
        to_upsert = [
            guid
            for guid, payload in tasks.items()
            if guid not in cached or cached.get(guid) != payload
        ]

        rows = [_extract_task_row(tasks[guid], guid) for guid in to_upsert]

        with conn:
            for row in rows:
                conn.execute(
                    '''
                    INSERT INTO tasks (guid, gid, url, phase_state, title, total, payload, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(guid) DO UPDATE SET
                        gid = excluded.gid,
                        url = excluded.url,
                        phase_state = excluded.phase_state,
                        title = excluded.title,
                        total = excluded.total,
                        payload = excluded.payload,
                        updated_at = excluded.updated_at
                    ''',
                    (
                        row['guid'],
                        row['gid'],
                        row['url'],
                        row['phase_state'],
                        row['title'],
                        row['total'],
                        row['payload'],
                        now_ts,
                    ),
                )
            # Maintain task_tags for upserted tasks.
            for guid in to_upsert:
                _sync_task_tags(conn, guid, tasks[guid])
            for guid in to_delete:
                conn.execute('DELETE FROM task_tags WHERE guid = ?', (str(guid),))
                conn.execute('DELETE FROM tasks WHERE guid = ?', (str(guid),))

        _TASKS_CACHE[db_path] = dict(tasks)
    finally:
        conn.close()


def _load_tasks_sqlite(db_path: str = TASKS_DB_FILE) -> Dict[str, Any]:
    _ensure_schema_once(db_path)
    conn = _connect(db_path)
    try:
        rows = conn.execute(
            'SELECT guid, payload, phase_state FROM tasks ORDER BY updated_at DESC'
        ).fetchall()
    finally:
        conn.close()

    tasks: Dict[str, Any] = {}
    for row in rows:
        guid = str(row['guid'] or '')
        if not guid:
            continue
        payload_text = row['payload']
        try:
            payload = json.loads(payload_text)
        except Exception:
            continue
        if not isinstance(payload, dict):
            continue
        payload['guid'] = str(payload.get('guid', guid) or guid)
        phase_state = int(row['phase_state'] or TASK_STATE_WAITING)
        payload['state'] = phase_state
        payload.pop('top_status', None)
        tasks[guid] = payload
    _TASKS_CACHE[db_path] = dict(tasks)
    return tasks


def _atomic_save_json(path: str, data: Dict[str, Any]) -> None:
    tmp_path = '%s.next' % path
    with open(tmp_path, 'w') as f:
        f.write(json.dumps(data))
    if os.path.exists(path):
        os.remove(path)
    os.rename(tmp_path, path)


def _load_json(path: str) -> Dict[str, Any]:
    if not os.path.exists(path):
        return {}
    with open(path) as f:
        return json.loads(f.read())


def save_tasks(tasks: Dict[str, Any], path: str = TASKS_DB_FILE) -> None:
    _save_tasks_sqlite(tasks, path)


def save_single_task(
    guid: str,
    task_payload: Dict[str, Any],
    db_path: str = TASKS_DB_FILE,
    touch: bool = True,
) -> None:
    """Upsert one task row.

    ``touch=False`` leaves ``updated_at`` untouched: used for repairs made
    while serving a read (rebuilding file maps), which are not task updates.
    """
    _ensure_schema_once(db_path)
    conn = _connect(db_path)
    now_ts = int(time.time())
    try:
        row = _extract_task_row(task_payload, guid)
        # Keep the timestamp of the existing row when this is not a real update.
        updated_at_sql = 'updated_at = excluded.updated_at' if touch else 'updated_at = tasks.updated_at'
        with conn:
            conn.execute(
                '''
                INSERT INTO tasks (guid, gid, url, phase_state, title, total, payload, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(guid) DO UPDATE SET
                    gid = excluded.gid,
                    url = excluded.url,
                    phase_state = excluded.phase_state,
                    title = excluded.title,
                    total = excluded.total,
                    payload = excluded.payload,
                    %s
                '''
                % updated_at_sql,
                (
                    row['guid'],
                    row['gid'],
                    row['url'],
                    row['phase_state'],
                    row['title'],
                    row['total'],
                    row['payload'],
                    now_ts,
                ),
            )
            # Maintain task_tags from the payload dict.
            _sync_task_tags(conn, row['guid'], task_payload)
            # Sync FTS5 index: insert/replace the title column.
            conn.execute(
                'INSERT OR REPLACE INTO tasks_fts(rowid, title) '
                'SELECT rowid, ? FROM tasks WHERE guid = ?',
                (row['title'], row['guid']),
            )
        cached = _TASKS_CACHE.get(db_path)
        if cached is not None:
            cached[guid] = dict(task_payload)
    finally:
        conn.close()


def load_tasks(path: str = TASKS_DB_FILE) -> Dict[str, Any]:
    return _load_tasks_sqlite(path)


# ---------------------------------------------------------------------------
# On-demand query / access functions.
#
# These never touch `_TASKS_CACHE` (except save_task_from_active) and never
# load more than the requested rows. They are the foundation for the
# DB-as-source-of-truth model: callers hydrate a single Task only when they
# actually need to execute it, and listing/status APIs read lightweight
# columns directly from SQLite.
# ---------------------------------------------------------------------------

_LIGHT_COLUMNS = 'guid, gid, url, phase_state, title, total'

_ORDER_BY_WHITELIST = {
    'updated_at': 'updated_at',
    'gid': "CAST(NULLIF(gid, '') AS INTEGER)",
    'phase_state': 'phase_state',
    'title': 'title',
    'guid': 'guid',
}


def _row_to_light_dict(row: sqlite3.Row) -> Dict[str, Any]:
    return {
        'guid': str(row['guid'] or ''),
        'gid': str(row['gid'] or ''),
        'url': str(row['url'] or ''),
        'phase_state': int(row['phase_state'] if row['phase_state'] is not None else TASK_STATE_WAITING),
        'title': str(row['title'] or '') if row['title'] is not None else '',
        'total': int(row['total'] or 0) if row['total'] is not None else 0,
    }


def _parse_search_query(q: str) -> Tuple[List[str], List[Tuple[str, str]]]:
    """Split a search query into free-text terms and structured tag filters.

    - Terms containing ':' and NOT wrapped in double quotes are treated as
      ``namespace:value`` tag filters.
    - Quoted terms (``"..."``) are ALWAYS free-text, even if they contain ':'.
      Quotes serve as both grouping (multi-word terms stay together) and
      literal-text marker for ':'.
    - A quoted value after a namespace prefix (``category:"Game CG"``) is
      treated as one structured filter value.
    - All other terms (CJK text, bare words) become free-text terms matched
      against the FTS title index AND via exact tag value lookup.
    - A bare ``namespace:`` (no value after ':') yields a prefix filter.

    Returns (free_terms, tag_filters) where each tag_filter is (ns, val).

    Example:
        'male:feminization "breast expansion" 私は女の子が好'
        → (['breast expansion', '私は女の子が好'], [('male', 'feminization')])
    """
    if not q or not q.strip():
        return [], []

    # Parse raw string preserving quote state so we know which terms were
    # explicitly quoted (→ always free-text, even with ':' inside).
    raw_terms: List[Tuple[str, bool]] = []  # (term, was_quoted)
    i = 0
    q = q.strip()
    while i < len(q):
        if q[i] == ' ':
            i += 1
            continue
        if q[i] == '"':
            j = q.index('"', i + 1) if '"' in q[i + 1:] else len(q)
            term = q[i + 1:j]
            i = j + 1
            if term:
                raw_terms.append((term, True))
        else:
            j = i
            while j < len(q) and q[j] not in (' ', '"'):
                j += 1
            term = q[i:j]
            i = j
            # Allow quoted values after a namespace prefix, e.g.
            # category:"Game CG" or translation:"chinese text".
            if j < len(q) and q[j] == '"' and ':' in term:
                k = q.index('"', j + 1) if '"' in q[j + 1:] else len(q)
                term += q[j + 1:k]
                i = k + 1
            if term:
                raw_terms.append((term, False))

    free_terms: List[str] = []
    tag_filters: List[Tuple[str, str]] = []
    for term, was_quoted in raw_terms:
        if was_quoted:
            # Quoted terms are always free-text (literal text grouping).
            free_terms.append(term)
            continue
        colon = term.find(':')
        if colon >= 0:
            ns = term[:colon].strip()
            val = term[colon + 1:].strip()
            if ns:
                tag_filters.append((ns, val))
                continue
        free_terms.append(term)
    return free_terms, tag_filters


def _parse_search_terms(q: str) -> List[str]:
    """Parse a search query string into space-separated terms, respecting
    double-quoted substrings within a term. Inner quotes are stripped.

    Example: '测试 translation:"chinese text" misc:group'
    → ['测试', 'translation:chinese text', 'misc:group']
    """
    if not q or not q.strip():
        return []
    terms = []
    i = 0
    q = q.strip()
    while i < len(q):
        if q[i] == ' ':
            i += 1
            continue
        j = i
        while j < len(q) and q[j] not in (' ', '"'):
            j += 1
        if j < len(q) and q[j] == '"':
            k = q.index('"', j + 1) if '"' in q[j+1:] else len(q)
            # include the quoted part but strip the quote chars themselves
            term = q[i:j] + q[j+1:k]
            i = k + 1
        else:
            term = q[i:j]
            i = j
        if term:
            terms.append(term)
    return terms


# ---------------------------------------------------------------------------
# Tag search execution plans.
#
# Every search term is turned into a "set of task rowids" expression.  The
# query then runs in one of four shapes, picked from the term count and the
# size of the hit set:
#
#   list / filtered  no ``q`` at all - the historical listing, unchanged.
#   set              materialise the AND-intersection of all terms as a temp
#                    table of rowids, then let the ORDER BY index drive the
#                    scan (CROSS JOIN pins the join order, INDEXED BY pins the
#                    index).  Membership becomes an in-memory lookup instead of
#                    a per-row b-tree probe into a 5.3M row table.
#   tag_exists       one tag filter (exact value or ``namespace:`` prefix) whose
#                    hit set is dense: skip the temp table and probe task_tags
#                    directly, stopping as soon as the page is full.  A denser
#                    filter needs fewer candidates, so this is the *fast* path
#                    for popular tags.
#   empty_*          the hit set is empty, so the answer is known without
#                    touching ``tasks`` at all.
#
# Rowids are the set key because ``tasks_fts.rowid`` already mirrors
# ``tasks.rowid``: tag hits convert through the covering guid index (no table
# access) and FTS hits need no conversion.  Converting rowid -> guid instead
# would fetch a full row per hit (measured 1.8 s for 6k hits), which is what
# made the old plan take tens of seconds.
# ---------------------------------------------------------------------------

# Indexes that satisfy a search's ORDER BY expression and carry the rowid, so
# the membership test never has to touch the table.
_SEARCH_ORDER_INDEX = {
    'gid': 'idx_tasks_gid_num',
    'updated_at': 'idx_tasks_updated_at',
}

# Switch a single exact tag from "materialise" to "probe while scanning" once
# matches are common enough that LIMIT rows show up within a few dozen
# candidates.  Calibrated on the 180k task DB: materialising costs ~6us per hit
# while the probing scan costs ~3ms per candidate, so the two curves cross near
# 14% of the table.  The absolute floor keeps small databases on the simple path.
_SEARCH_DENSE_RATIO = 0.14
_SEARCH_DENSE_MIN = 5000

_SEARCH_SET_TABLE = 'qset'

_SEARCH_TOTAL_TTL = 5.0
_SEARCH_TOTAL_CACHE: Dict[str, Any] = {'at': 0.0, 'value': 0}


def _total_task_count(conn: sqlite3.Connection) -> int:
    """Task row count, cached briefly; only used to pick a search plan."""
    now = time.time()
    if now - float(_SEARCH_TOTAL_CACHE.get('at') or 0.0) < _SEARCH_TOTAL_TTL:
        return int(_SEARCH_TOTAL_CACHE.get('value') or 0)
    value = int(conn.execute('SELECT COUNT(*) FROM tasks').fetchone()[0] or 0)
    _SEARCH_TOTAL_CACHE['at'] = now
    _SEARCH_TOTAL_CACHE['value'] = value
    return value


def _fts_match_query(term: str) -> str:
    # FTS5 MATCH with a double-quoted term for phrase/substring matching.
    return '"%s"' % term.replace('"', '""')


def _prefix_range(prefix: str) -> Tuple[str, str]:
    """Return ``[low, high)`` bounds matching ``tag LIKE 'prefix%'``.

    A bound ``LIKE`` parameter cannot use the tag index (SQLite needs the
    pattern at prepare time to extract a prefix), so a namespace prefix like
    ``group:`` would scan all 5.3M tag rows.  An explicit range on the same
    prefix is indexed and means exactly the same thing.
    """
    last = prefix[-1]
    if ord(last) >= 0xFF:
        return prefix, prefix + '\uffff'
    return prefix, prefix[:-1] + chr(ord(last) + 1)


def _search_tag_count(conn: sqlite3.Connection, tag: str) -> int:
    return int(
        conn.execute('SELECT COUNT(*) FROM task_tags WHERE tag = ?', (tag,))
        .fetchone()[0] or 0
    )


def _search_tag_prefix_count(conn: sqlite3.Connection, low: str, high: str) -> int:
    return int(
        conn.execute(
            'SELECT COUNT(*) FROM task_tags WHERE tag >= ? AND tag < ?', (low, high)
        ).fetchone()[0] or 0
    )


def _exact_tag_value(ns: str, val: str) -> str:
    """Tag string probed by ``task_tags.tag = ?`` for a structured filter."""
    if ns.lower() == 'category':
        return 'category:%s' % val.lower()
    return '%s:%s' % (ns, val)


def _prefix_tag_value(ns: str) -> str:
    """Tag prefix matched by a ``namespace:`` (empty value) filter."""
    return 'category:' if ns.lower() == 'category' else '%s:' % ns


def _free_term_sql(term: str) -> Tuple[str, List[Any]]:
    """Rowid set for a free-text term: exact tag value OR FTS title match."""
    sql = (
        'SELECT rowid FROM tasks WHERE guid IN '
        '(SELECT guid FROM task_tags WHERE tag = ?) '
        'UNION '
        'SELECT rowid FROM tasks_fts WHERE tasks_fts MATCH ?'
    )
    return sql, [term, _fts_match_query(term)]


def _tag_term_sql(ns: str, val: str) -> Tuple[str, List[Any]]:
    """Rowid set for a ``namespace:value`` (exact) or ``namespace:`` (prefix) filter."""
    exact = (
        'SELECT rowid FROM tasks WHERE guid IN '
        '(SELECT guid FROM task_tags WHERE tag = ?)'
    )
    prefix = (
        'SELECT rowid FROM tasks WHERE guid IN '
        '(SELECT guid FROM task_tags WHERE tag >= ? AND tag < ?)'
    )
    if ns.lower() == 'category':
        val = val.lower()
        if val:
            return exact, ['category:%s' % val]
    elif val:
        return exact, ['%s:%s' % (ns, val)]
    low, high = _prefix_range(_prefix_tag_value(ns))
    return prefix, [low, high]


def _materialize_search_set(
    conn: sqlite3.Connection,
    free_terms: List[str],
    tag_filters: List[Tuple[str, str]],
) -> int:
    """Materialise the AND-intersection of all terms as temp ``qset(rid)``.

    Terms are folded in one at a time (``DELETE ... WHERE rid NOT IN``) so an
    arbitrary number of search terms needs one temporary table, not one per
    term.  Returns the number of matching tasks.
    """
    terms: List[Tuple[str, List[Any]]] = []
    for term in free_terms:
        terms.append(_free_term_sql(term))
    for ns, val in tag_filters:
        terms.append(_tag_term_sql(ns, val))
    if not terms:
        return 0

    conn.execute(
        'CREATE TEMP TABLE IF NOT EXISTS %s(rid INTEGER PRIMARY KEY)'
        % _SEARCH_SET_TABLE
    )
    conn.execute('DELETE FROM %s' % _SEARCH_SET_TABLE)
    sql, params = terms[0]
    conn.execute('INSERT INTO %s(rid) %s' % (_SEARCH_SET_TABLE, sql), params)
    for sql, params in terms[1:]:
        conn.execute(
            'DELETE FROM %s WHERE rid NOT IN (%s)' % (_SEARCH_SET_TABLE, sql),
            params,
        )
    row = conn.execute('SELECT COUNT(*) FROM %s' % _SEARCH_SET_TABLE).fetchone()
    return int(row[0] or 0)


def _execute_task_query(
    conn: sqlite3.Connection,
    *,
    free_terms: List[str],
    tag_filters: List[Tuple[str, str]],
    where: List[str],
    params: List[Any],
    order_col: str,
    order_by: str,
    order_dir: str,
    limit: int,
    offset: int,
) -> Tuple[int, List[Any], str, int]:
    """Run one task query and return ``(total, rows, plan, hit_set_size)``."""
    if not free_terms and not tag_filters:
        where_clause = (' WHERE ' + ' AND '.join(where)) if where else ''
        total = int(
            conn.execute('SELECT COUNT(*) FROM tasks%s' % where_clause, params)
            .fetchone()[0] or 0
        )
        rows = conn.execute(
            'SELECT %s FROM tasks%s ORDER BY %s %s LIMIT ? OFFSET ?'
            % (_LIGHT_COLUMNS, where_clause, order_col, order_dir),
            list(params) + [limit, offset],
        ).fetchall()
        return total, rows, ('filtered' if where else 'list'), 0

    order_index = _SEARCH_ORDER_INDEX.get(order_by)

    # A single tag filter - exact value or ``namespace:`` prefix: the tag index
    # answers both "how many" and "does this row match" without materialising.
    if not free_terms and len(tag_filters) == 1:
        ns, val = tag_filters[0]
        if val:
            probe = 'tag = ?'
            probe_params: List[Any] = [_exact_tag_value(ns, val)]
            n = _search_tag_count(conn, probe_params[0])
        else:
            low, high = _prefix_range(_prefix_tag_value(ns))
            probe = 'tag >= ? AND tag < ?'
            probe_params = [low, high]
            n = _search_tag_prefix_count(conn, low, high)
        if n == 0:
            return 0, [], 'empty_tag', 0
        if (
            order_index
            and not where
            and n >= _SEARCH_DENSE_MIN
            and n >= _total_task_count(conn) * _SEARCH_DENSE_RATIO
        ):
            rows = conn.execute(
                'SELECT %s FROM tasks INDEXED BY %s WHERE EXISTS '
                '(SELECT 1 FROM task_tags WHERE guid = tasks.guid AND %s) '
                'ORDER BY %s %s LIMIT ? OFFSET ?'
                % (_LIGHT_COLUMNS, order_index, probe, order_col, order_dir),
                list(probe_params) + [limit, offset],
            ).fetchall()
            return n, rows, 'tag_exists', n

    n = _materialize_search_set(conn, free_terms, tag_filters)
    if n == 0:
        return 0, [], 'empty_set', 0

    where_clause = (' WHERE ' + ' AND '.join(where)) if where else ''
    if where:
        # Count by walking the (usually small) hit set: the opposite join order
        # would let SQLite scan tasks through an unrelated index and probe the
        # temp set once per row.
        total = int(
            conn.execute(
                'SELECT COUNT(*) FROM %s CROSS JOIN tasks ON tasks.rowid = %s.rid%s'
                % (_SEARCH_SET_TABLE, _SEARCH_SET_TABLE, where_clause),
                params,
            ).fetchone()[0] or 0
        )
    else:
        total = n
    # With extra filters the ORDER BY index is a trap: it would fetch every
    # candidate row just to evaluate the filter (a sparse tag means ~180k row
    # reads).  Driving from the hit set costs O(hits) instead.
    from_clause = 'tasks'
    if order_index and not where:
        from_clause = 'tasks INDEXED BY %s' % order_index
    rows = conn.execute(
        'SELECT %s FROM %s CROSS JOIN %s ON %s.rid = tasks.rowid%s '
        'ORDER BY %s %s LIMIT ? OFFSET ?'
        % (
            _LIGHT_COLUMNS,
            from_clause,
            _SEARCH_SET_TABLE,
            _SEARCH_SET_TABLE,
            where_clause,
            order_col,
            order_dir,
        ),
        list(params) + [limit, offset],
    ).fetchall()
    return total, rows, 'set', n


def _build_task_filters(
    *,
    states: Optional[List[int]] = None,
    tags: Optional[List[str]] = None,
    gid: Optional[str] = None,
    url: Optional[str] = None,
) -> Tuple[List[str], List[Any]]:
    """Build the SQL predicates (and parameters) for the non-search filters."""
    where: List[str] = []
    params: List[Any] = []
    if states:
        # OR-match any of the given phase_states.
        normalized = [int(s) for s in states if s is not None]
        if normalized:
            placeholders = ', '.join('?' for _ in normalized)
            where.append('phase_state IN (%s)' % placeholders)
            params.extend(normalized)
    if tags:
        # OR-match tasks that carry any of the requested tags.
        # Tags are normalized into the task_tags table (indexed by tag).
        normalized_tags = [str(t) for t in tags if t]
        normalized_tags = [
            'category:' + t.split(':', 1)[1].lower()
            if t.lower().startswith('category:') and ':' in t
            else t
            for t in normalized_tags
        ]
        if normalized_tags:
            tag_placeholders = ', '.join('?' for _ in normalized_tags)
            # Semi-join from the tag index.  A correlated EXISTS here would make
            # SQLite probe task_tags once per task row (the exact pathology the
            # q= path avoids), so keep the membership test uncorrelated.
            where.append(
                'guid IN (SELECT guid FROM task_tags WHERE tag IN (%s))'
                % tag_placeholders
            )
            params.extend(normalized_tags)
    if gid:
        where.append('gid = ?')
        params.append(str(gid))
    if url:
        where.append('url = ?')
        params.append(str(url))
    return where, params


def query_tasks(
    *,
    states: Optional[List[int]] = None,
    tags: Optional[List[str]] = None,
    gid: Optional[str] = None,
    url: Optional[str] = None,
    q: Optional[str] = None,
    offset: int = 0,
    limit: int = 100,
    order_by: str = 'updated_at',
    order_dir: str = 'DESC',
    db_path: str = TASKS_DB_FILE,
) -> Tuple[int, List[Dict[str, Any]]]:
    """Query lightweight task columns with optional filters and pagination.

    Filters (all AND-combined):
      - states: match tasks whose phase_state is in this list (OR within the list).
      - tags:   match tasks having ANY of these tags (OR within the list). Tags
                are normalized into the ``task_tags`` table with an indexed
                ``tag`` column for efficient exact-match and LIKE lookups.
      - gid/url: exact match.
      - q:      space-separated search terms; ALL must match.  Terms containing
                ':' are treated as ``namespace:value`` tag filters (exact or
                prefix match via the task_tags index).  The ``category``
                namespace is matched case-insensitively against the gallery
                category.  All other terms are free-text: matched against
                title via FTS5 trigram AND against tag bare values via exact
                index lookup.

    ``q`` is executed by materialising the hit set as task rowids and letting
    the ORDER BY index drive the scan (or, for a single dense tag, by probing
    the tag index while scanning and stopping once the page is full) - see the
    plan-selection comment above.  Semantics are unchanged; only the execution
    shape differs.

    Returns (total_count, [light_dict, ...]). The returned dicts never include
    the payload, even when ``tags`` filtering read it internally.
    """
    t0 = time.perf_counter()
    _ensure_schema_once(db_path)
    order_col = _ORDER_BY_WHITELIST.get(order_by, 'updated_at')
    direction = 'DESC' if str(order_dir).upper() == 'DESC' else 'ASC'

    where, params = _build_task_filters(
        states=states, tags=tags, gid=gid, url=url
    )
    free_terms: List[str] = []
    tag_filters: List[Tuple[str, str]] = []
    if q:
        free_terms, tag_filters = _parse_search_query(q)

    offset = max(0, int(offset or 0))
    limit = max(1, min(1000, int(limit or 100)))
    t1 = time.perf_counter()

    conn = _connect(db_path)
    try:
        t2 = time.perf_counter()
        total, rows, plan, hits = _execute_task_query(
            conn,
            free_terms=free_terms,
            tag_filters=tag_filters,
            where=where,
            params=params,
            order_col=order_col,
            order_by=order_by,
            order_dir=direction,
            limit=limit,
            offset=offset,
        )
        t3 = time.perf_counter()
    finally:
        conn.close()

    result_total = int(total or 0)
    result_rows = [_row_to_light_dict(r) for r in rows]
    t4 = time.perf_counter()

    # A plain listing is polled every few seconds by the dashboard; only log it
    # at INFO when the caller actually asked for something specific.
    log_fn = _log.info if (q or tags or states or gid or url) else _log.debug
    log_fn(
        'query_tasks | total=%d returned=%d | plan=%s hits=%d build=%.1fms db=%.1fms rows=%.1fms total=%.1fms | '
        'states=%s tags=%s gid=%s q=%s order=%s/%s limit=%d offset=%d',
        result_total, len(result_rows), plan, hits,
        (t1 - t0) * 1000, (t3 - t2) * 1000, (t4 - t3) * 1000, (t4 - t0) * 1000,
        states, tags, gid, q, order_by, order_dir, limit, offset,
    )

    return result_total, result_rows


def get_task_row(guid: str, db_path: str = TASKS_DB_FILE) -> Optional[Dict[str, Any]]:
    """Return lightweight columns for a single task, or None if not found."""
    _ensure_schema_once(db_path)
    conn = _connect(db_path)
    try:
        row = conn.execute(
            'SELECT %s FROM tasks WHERE guid = ?' % _LIGHT_COLUMNS, (str(guid),)
        ).fetchone()
    finally:
        conn.close()
    return _row_to_light_dict(row) if row else None


def find_guid_by_gid(gid: str, db_path: str = TASKS_DB_FILE) -> Optional[str]:
    """Return the guid for a given gallery id, or None. Uses the UNIQUE gid index."""
    _ensure_schema_once(db_path)
    conn = _connect(db_path)
    try:
        row = conn.execute(
            'SELECT guid FROM tasks WHERE gid = ?', (str(gid),)
        ).fetchone()
    finally:
        conn.close()
    return str(row['guid']) if row else None


def find_guid_by_url(url: str, db_path: str = TASKS_DB_FILE) -> Optional[str]:
    """Return the guid for a given gallery url, or None."""
    _ensure_schema_once(db_path)
    conn = _connect(db_path)
    try:
        row = conn.execute(
            'SELECT guid FROM tasks WHERE url = ?', (str(url),)
        ).fetchone()
    finally:
        conn.close()
    return str(row['guid']) if row else None


def load_task_payload(guid: str, db_path: str = TASKS_DB_FILE) -> Optional[Dict[str, Any]]:
    """Load and json-parse the full payload for a single task. Used for hydration."""
    _ensure_schema_once(db_path)
    conn = _connect(db_path)
    try:
        row = conn.execute(
            'SELECT payload, phase_state FROM tasks WHERE guid = ?', (str(guid),)
        ).fetchone()
    finally:
        conn.close()
    if not row:
        return None
    try:
        payload = json.loads(row['payload'])
    except Exception:
        return None
    if not isinstance(payload, dict):
        return None
    payload['guid'] = str(payload.get('guid', guid) or guid)
    payload['state'] = int(row['phase_state'] or TASK_STATE_WAITING)
    payload.pop('top_status', None)
    return payload


def save_task_from_active(task, db_path: str = TASKS_DB_FILE, touch: bool = True) -> None:
    """Persist an active Task object back to the DB (single-row upsert).

    Maintains `_TASKS_CACHE` so subsequent save_single_task diffing is cheap.
    The cache now only ever holds active tasks, so its size is bounded by the
    async task concurrency cap.  ``touch=False`` keeps ``updated_at`` as is.
    """
    payload = task.to_dict()
    save_single_task(str(task.guid), payload, db_path, touch=touch)


def update_task_state(guid: str, phase_state: int, db_path: str = TASKS_DB_FILE) -> None:
    """Lightweight state-only update (pause/resume/retry). Does not rewrite payload."""
    _ensure_schema_once(db_path)
    conn = _connect(db_path)
    now_ts = int(time.time())
    try:
        with conn:
            conn.execute(
                'UPDATE tasks SET phase_state = ?, updated_at = ? WHERE guid = ?',
                (int(phase_state), now_ts, str(guid)),
            )
    finally:
        conn.close()


def delete_task(guid: str, db_path: str = TASKS_DB_FILE) -> None:
    """Delete a single task row by guid."""
    _ensure_schema_once(db_path)
    conn = _connect(db_path)
    try:
        with conn:
            conn.execute('DELETE FROM task_tags WHERE guid = ?', (str(guid),))
            conn.execute(
                'DELETE FROM tasks_fts WHERE rowid = (SELECT rowid FROM tasks WHERE guid = ?)',
                (str(guid),),
            )
            conn.execute('DELETE FROM tasks WHERE guid = ?', (str(guid),))
    finally:
        conn.close()
    cached = _TASKS_CACHE.get(db_path)
    if cached is not None:
        cached.pop(str(guid), None)


def count_tasks_by_state(db_path: str = TASKS_DB_FILE) -> Dict[int, int]:
    """Return {phase_state: count} for all tasks. Single GROUP BY query."""
    _ensure_schema_once(db_path)
    conn = _connect(db_path)
    try:
        rows = conn.execute(
            'SELECT phase_state, COUNT(*) FROM tasks GROUP BY phase_state'
        ).fetchall()
    finally:
        conn.close()
    return {int(row[0]): int(row[1]) for row in rows}


def list_waiting_guids(db_path: str = TASKS_DB_FILE) -> List[str]:
    """Return guids of all tasks that should be re-enqueued on startup, oldest
    first.  Includes WAITING (1) as well as mid-processing states (2–19) that
    were interrupted by a previous shutdown.  Excludes PAUSED (0), FINISHED
    (20), and all error/terminal states (<0)."""
    _ensure_schema_once(db_path)
    conn = _connect(db_path)
    try:
        rows = conn.execute(
            'SELECT guid FROM tasks WHERE phase_state > ? AND phase_state < ? ORDER BY updated_at ASC',
            (TASK_STATE_PAUSED, TASK_STATE_FINISHED),
        ).fetchall()
    finally:
        conn.close()
    return [str(row['guid']) for row in rows]


def count_active_tasks(
    state_low: int = TASK_STATE_WAITING,
    state_high: int = 20,
    db_path: str = TASKS_DB_FILE,
) -> int:
    """Count tasks whose phase_state is in [state_low, state_high) — i.e. tasks
    that are still being worked on (waiting through make_archive). Used by the
    CLI to decide whether the process can exit."""
    _ensure_schema_once(db_path)
    conn = _connect(db_path)
    try:
        row = conn.execute(
            'SELECT COUNT(*) FROM tasks WHERE phase_state >= ? AND phase_state < ?',
            (int(state_low), int(state_high)),
        ).fetchone()
    finally:
        conn.close()
    return int(row[0] or 0)


def save_cookies(cookies: Dict[str, Any], path: str = COOKIES_FILE) -> None:
    _atomic_save_json(path, {'cookies': cookies})


def load_cookies(path: str = COOKIES_FILE) -> Dict[str, Any]:
    data = _load_json(path)
    cookies = data.get('cookies', {})
    return cookies if isinstance(cookies, dict) else {}


def load_legacy_session(path: str = LEGACY_SESSION_FILE) -> Dict[str, Any]:
    return _load_json(path)


def has_tasks_file(path: str = TASKS_DB_FILE) -> bool:
    if not os.path.exists(path):
        return False
    conn = _connect(path)
    try:
        row = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='tasks'"
        ).fetchone()
        return row is not None
    finally:
        conn.close()


def has_cookies_file(path: str = COOKIES_FILE) -> bool:
    return os.path.exists(path)


def has_legacy_session_file(path: str = LEGACY_SESSION_FILE) -> bool:
    return os.path.exists(path)


def import_tasks_from_json(json_path: str = TASKS_FILE, db_path: str = TASKS_DB_FILE) -> Dict[str, int]:
    data = _load_json(json_path)
    raw_tasks = data.get('tasks', {})
    tasks = raw_tasks if isinstance(raw_tasks, dict) else {}

    deduped: Dict[str, Dict[str, Any]] = {}
    gid_seen: Dict[str, str] = {}
    skipped = 0

    for fallback_guid, payload in tasks.items():
        row = _extract_task_row(payload, str(fallback_guid or ''))
        if not row['guid'] or not row['gid']:
            skipped += 1
            continue
        if row['guid'] in deduped:
            skipped += 1
            continue
        if row['gid'] in gid_seen:
            skipped += 1
            continue
        gid_seen[row['gid']] = row['guid']
        deduped[row['guid']] = json.loads(row['payload'])

    _save_tasks_sqlite(deduped, db_path)

    # Backfill tasks_fts for newly imported tasks.
    _ensure_schema_once(db_path)
    conn = _connect(db_path)
    try:
        conn.execute(
            '''
            INSERT OR REPLACE INTO tasks_fts(rowid, title)
            SELECT rowid, title FROM tasks WHERE title IS NOT NULL
            '''
        )
    finally:
        conn.close()

    return {
        'source': len(tasks),
        'imported': len(deduped),
        'skipped': skipped,
    }


# ---------------------------------------------------------------------------
# Gallery subscriptions.
#
# A subscription tracks ONE gallery URL. When the gallery is superseded by a
# newer version, the row's url/gid/sethash are replaced in place (version_count
# tracks how many times this happened). Dedup is by gid (UNIQUE index).
# ---------------------------------------------------------------------------

_SUBSCRIPTION_COLUMNS = (
    'id, gid, url, sethash, title, enabled, last_check_at, next_check_at, '
    'last_status, last_error, last_new_version_url, version_count, created_at'
)


def _row_to_subscription(row: sqlite3.Row) -> Dict[str, Any]:
    return {
        'id': int(row['id']),
        'gid': str(row['gid'] or ''),
        'url': str(row['url'] or ''),
        'sethash': str(row['sethash'] or ''),
        'title': str(row['title'] or ''),
        'enabled': bool(row['enabled']),
        'last_check_at': int(row['last_check_at']) if row['last_check_at'] is not None else None,
        'next_check_at': int(row['next_check_at'] or 0),
        'last_status': str(row['last_status'] or ''),
        'last_error': str(row['last_error'] or ''),
        'last_new_version_url': str(row['last_new_version_url'] or ''),
        'version_count': int(row['version_count'] or 0),
        'created_at': int(row['created_at'] or 0),
    }


def add_subscription(
    gid: str,
    url: str,
    sethash: str = '',
    title: str = '',
    *,
    next_check_at: int = 0,
    db_path: str = TASKS_DB_FILE,
) -> Optional[Dict[str, Any]]:
    """Insert a subscription. Returns the row, or None if gid already exists."""
    _ensure_schema_once(db_path)
    conn = _connect(db_path)
    try:
        with conn:
            cur = conn.execute(
                '''
                INSERT INTO subscriptions
                    (gid, url, sethash, title, next_check_at, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ''',
                (str(gid), str(url), str(sethash), str(title),
                 int(next_check_at), int(time.time())),
            )
            new_id = int(cur.lastrowid or 0)
        row = conn.execute(
            'SELECT %s FROM subscriptions WHERE id = ?' % _SUBSCRIPTION_COLUMNS,
            (new_id,),
        ).fetchone()
        return _row_to_subscription(row) if row else None
    except sqlite3.IntegrityError:
        return None
    finally:
        conn.close()


def get_subscription(sub_id: int, db_path: str = TASKS_DB_FILE) -> Optional[Dict[str, Any]]:
    _ensure_schema_once(db_path)
    conn = _connect(db_path)
    try:
        row = conn.execute(
            'SELECT %s FROM subscriptions WHERE id = ?' % _SUBSCRIPTION_COLUMNS,
            (int(sub_id),),
        ).fetchone()
    finally:
        conn.close()
    return _row_to_subscription(row) if row else None


def get_subscription_by_gid(gid: str, db_path: str = TASKS_DB_FILE) -> Optional[Dict[str, Any]]:
    _ensure_schema_once(db_path)
    conn = _connect(db_path)
    try:
        row = conn.execute(
            'SELECT %s FROM subscriptions WHERE gid = ?' % _SUBSCRIPTION_COLUMNS,
            (str(gid),),
        ).fetchone()
    finally:
        conn.close()
    return _row_to_subscription(row) if row else None


def list_subscriptions(db_path: str = TASKS_DB_FILE) -> List[Dict[str, Any]]:
    _ensure_schema_once(db_path)
    conn = _connect(db_path)
    try:
        rows = conn.execute(
            'SELECT %s FROM subscriptions ORDER BY created_at DESC' % _SUBSCRIPTION_COLUMNS
        ).fetchall()
    finally:
        conn.close()
    return [_row_to_subscription(r) for r in rows]


def list_due_subscriptions(now_ts: int, db_path: str = TASKS_DB_FILE) -> List[Dict[str, Any]]:
    """Enabled subscriptions whose next_check_at is due, oldest first."""
    _ensure_schema_once(db_path)
    conn = _connect(db_path)
    try:
        rows = conn.execute(
            '''
            SELECT %s FROM subscriptions
            WHERE enabled = 1 AND next_check_at <= ?
            ORDER BY next_check_at ASC
            ''' % _SUBSCRIPTION_COLUMNS,
            (int(now_ts),),
        ).fetchall()
    finally:
        conn.close()
    return [_row_to_subscription(r) for r in rows]


def next_subscription_check_time(db_path: str = TASKS_DB_FILE) -> Optional[int]:
    """Soonest next_check_at among enabled subscriptions, or None if empty."""
    _ensure_schema_once(db_path)
    conn = _connect(db_path)
    try:
        row = conn.execute(
            'SELECT MIN(next_check_at) FROM subscriptions WHERE enabled = 1'
        ).fetchone()
    finally:
        conn.close()
    return int(row[0]) if row and row[0] is not None else None


def update_subscription_fields(sub_id: int, fields: Dict[str, Any], db_path: str = TASKS_DB_FILE) -> bool:
    """Update arbitrary columns on a subscription row. Returns True if a row changed.

    The `gid` column is excluded here — use replace_subscription_link() for
    link replacement so the UNIQUE constraint is handled properly.
    """
    allowed = {
        'url', 'sethash', 'title', 'enabled', 'last_check_at', 'next_check_at',
        'last_status', 'last_error', 'last_new_version_url', 'version_count',
    }
    updates = {k: v for k, v in fields.items() if k in allowed}
    if not updates:
        return False
    sets = ', '.join('%s = ?' % k for k in updates)
    params = list(updates.values()) + [int(sub_id)]
    _ensure_schema_once(db_path)
    conn = _connect(db_path)
    try:
        with conn:
            cur = conn.execute(
                'UPDATE subscriptions SET %s WHERE id = ?' % sets, params
            )
            return cur.rowcount > 0
    finally:
        conn.close()


def replace_subscription_link(
    sub_id: int,
    new_gid: str,
    new_url: str,
    new_sethash: str = '',
    new_title: str = '',
    *,
    last_new_version_url: str = '',
    db_path: str = TASKS_DB_FILE,
) -> bool:
    """Point a subscription at a new gallery version.

    If another row already tracks new_gid (e.g. the user subscribed to the
    newer version independently), that older conflicting row is removed so the
    UNIQUE gid index holds one row per gallery version.
    """
    _ensure_schema_once(db_path)
    conn = _connect(db_path)
    new_gid = str(new_gid)
    try:
        with conn:
            conn.execute(
                'DELETE FROM subscriptions WHERE gid = ? AND id != ?',
                (new_gid, int(sub_id)),
            )
            cur = conn.execute(
                '''
                UPDATE subscriptions SET
                    gid = ?, url = ?, sethash = ?,
                    title = CASE WHEN ? != '' THEN ? ELSE title END,
                    version_count = version_count + 1,
                    last_status = 'new_version',
                    last_new_version_url = ?
                WHERE id = ?
                ''',
                (new_gid, str(new_url), str(new_sethash),
                 str(new_title), str(new_title), str(last_new_version_url),
                 int(sub_id)),
            )
            return cur.rowcount > 0
    finally:
        conn.close()


def delete_subscription(sub_id: int, db_path: str = TASKS_DB_FILE) -> bool:
    _ensure_schema_once(db_path)
    conn = _connect(db_path)
    try:
        with conn:
            cur = conn.execute(
                'DELETE FROM subscriptions WHERE id = ?', (int(sub_id),)
            )
            return cur.rowcount > 0
    finally:
        conn.close()


def schedule_subscription_check(sub_id: int, next_check_at: int, db_path: str = TASKS_DB_FILE) -> bool:
    """Set the next check time (0 = due immediately)."""
    return update_subscription_fields(sub_id, {'next_check_at': int(next_check_at)}, db_path)


def defer_due_subscriptions(from_ts: int, defer_s: int, db_path: str = TASKS_DB_FILE) -> int:
    """Push all currently-due subscriptions forward by defer_s seconds.

    Used when a check round is aborted (e.g. IP ban) so the next round
    retries later instead of hammering the site immediately.
    """
    _ensure_schema_once(db_path)
    conn = _connect(db_path)
    try:
        with conn:
            cur = conn.execute(
                '''
                UPDATE subscriptions
                SET next_check_at = ? + ?
                WHERE enabled = 1 AND next_check_at <= ?
                ''',
                (int(from_ts), int(defer_s), int(from_ts)),
            )
            return cur.rowcount
    finally:
        conn.close()