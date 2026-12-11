"""Compatibility layer for the existing parameterized SQLite-style queries.
PostgreSQL transactions use an advisory transaction lock to preserve the pilot's
serialized multi-step writes. Revisit locking granularity before scaling.
"""
import re
from contextlib import contextmanager

class Row:
    def __init__(self, names, values): self._names, self._values = names, tuple(values)
    def keys(self): return self._names
    def __getitem__(self, key): return self._values[self._names.index(key)] if isinstance(key,str) else self._values[key]
    def __iter__(self): return iter(self._values)
    def __len__(self): return len(self._values)

def row_factory(cursor):
    names = tuple(c.name for c in cursor.description) if cursor.description else ()
    return lambda values: Row(names, values)

# These queries are internal, not supplied by a user.
INSERT_ID = re.compile(r'^\s*INSERT INTO (users|businesses|customers|rewards|dishes|ledger|subscription_payments)\s*\(', re.I)

def translate(sql, params=()):
    sql=sql.strip()
    if sql.upper().startswith('INSERT OR IGNORE INTO '):
        sql=re.sub(r'^INSERT OR IGNORE INTO ', 'INSERT INTO ', sql, flags=re.I)+' ON CONFLICT DO NOTHING'
    returning=bool(INSERT_ID.match(sql)) and not re.search(r'\bRETURNING\b', sql, re.I)
    if returning: sql += ' RETURNING id'
    if params: sql=sql.replace('%','%%').replace('?','%s')
    return sql, returning

class Result:
    def __init__(self, cursor, returning=False):
        self.rowcount=cursor.rowcount
        self.lastrowid=None
        # Buffer results, so existing code can use a result after connection closes.
        self.rows=iter(cursor.fetchall() if cursor.description else [])
        if returning:
            row=next(self.rows,None)
            self.lastrowid=row[0] if row else None
    def fetchone(self): return next(self.rows,None)
    def fetchall(self): return list(self.rows)
    def __iter__(self): return self.rows

class Connection:
    def __init__(self, conn): self.conn=conn
    def execute(self, sql, params=()):
        if sql.strip().upper()=='BEGIN IMMEDIATE':
            self.conn.execute('BEGIN')
            self.conn.execute('SELECT pg_advisory_xact_lock(947215603)')
            return None
        query, returning=translate(sql,params)
        with self.conn.cursor() as cur:
            cur.execute(query,params or None)
            return Result(cur,returning)

CONNECTION_OPTIONS = {
    'autocommit': True,
    'row_factory': row_factory,
    'connect_timeout': 8,
    'prepare_threshold': None,
}


def make_pool(url):
    from psycopg_pool import ConnectionPool

    return ConnectionPool(url, kwargs=CONNECTION_OPTIONS, min_size=1, max_size=8,
                          timeout=5, max_waiting=40, open=False, check=ConnectionPool.check_connection)


@contextmanager
def connect(url, pool=None):
    import psycopg

    source = pool.connection() if pool is not None else psycopg.connect(url, **CONNECTION_OPTIONS)
    with source as conn:
        try:
            yield Connection(conn)
        finally:
            # Pool contexts commit on normal exit. Preserve explicit commits only.
            if conn.info.transaction_status != psycopg.pq.TransactionStatus.IDLE:
                conn.execute('ROLLBACK')

# Le schéma (SQLite et PostgreSQL) est créé et mis à jour par migrations.py.
