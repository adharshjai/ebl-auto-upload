"""Local SQLite catalog. Original ARC files and PostgreSQL are never modified."""
from datetime import datetime, timezone
from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3
import time

import sql_catalog as common  # shared receipt/path validation; no PostgreSQL connection


class SQLiteCatalog:
    def __init__(self, path=None):
        base = Path(os.environ.get('LOCALAPPDATA', Path.home() / '.local' / 'share'))
        self.path = Path(path) if path else base / 'PCL_SQLite_Catalog' / 'catalog.sqlite3'

    def initialize(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.executescript('''
                PRAGMA foreign_keys=ON;
                CREATE TABLE IF NOT EXISTS datasets (
                    dataset_id TEXT PRIMARY KEY, title TEXT NOT NULL, session_id TEXT NOT NULL,
                    sample_id TEXT NOT NULL DEFAULT '', instrument TEXT NOT NULL DEFAULT '',
                    acquired_utc TEXT, arc_path TEXT NOT NULL UNIQUE, collection_id TEXT,
                    globus_path TEXT NOT NULL DEFAULT '', transport TEXT NOT NULL,
                    transfer_reference TEXT NOT NULL DEFAULT '', location_evidence TEXT NOT NULL,
                    is_simulation INTEGER, metadata TEXT NOT NULL DEFAULT '{}',
                    revision INTEGER NOT NULL DEFAULT 1,
                    created_utc TEXT NOT NULL, updated_utc TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS datasets_sample_idx ON datasets(sample_id);
                CREATE INDEX IF NOT EXISTS datasets_instrument_idx ON datasets(instrument);
                CREATE TABLE IF NOT EXISTS revisions (
                    dataset_id TEXT NOT NULL REFERENCES datasets(dataset_id),
                    revision INTEGER NOT NULL, saved_utc TEXT NOT NULL, snapshot TEXT NOT NULL,
                    PRIMARY KEY(dataset_id,revision)
                );
            ''')
        return self.status()

    def connect(self, readonly=False):
        if not self.path.exists():
            raise ValueError('SQLite catalog not initialized. Select Initialize / check database first.')
        db = sqlite3.connect(self.path.as_uri() + '?mode=ro', uri=True, timeout=5) if readonly else sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys=ON')
        if readonly:
            db.execute('PRAGMA query_only=ON')
        return db

    @staticmethod
    def row(value):
        result = dict(value)
        if 'metadata' in result:
            result['metadata'] = json.loads(result['metadata'])
        if 'is_simulation' in result and result['is_simulation'] is not None:
            result['is_simulation'] = bool(result['is_simulation'])
        return result

    def status(self):
        with closing(self.connect(readonly=True)) as db:
            count = db.execute('SELECT count(*) FROM datasets').fetchone()[0]
        return {'database': 'Local SQLite', 'records': count}

    def register(self, value):
        clean = common.validate(value)
        clean['metadata'] = json.dumps(clean['metadata'], ensure_ascii=False, allow_nan=False)
        if clean['acquired_utc'] is not None:
            clean['acquired_utc'] = clean['acquired_utc'].isoformat()
        now = datetime.now(timezone.utc).isoformat()
        cols = list(clean)
        placeholders = ','.join('?' for _ in cols)
        updates = ','.join(f'{name}=excluded.{name}' for name in cols if name != 'dataset_id')
        statement = (f"INSERT INTO datasets ({','.join(cols)},created_utc,updated_utc) "
            f"VALUES ({placeholders},?,?) ON CONFLICT(arc_path) DO UPDATE SET {updates}, "
            'revision=datasets.revision+1,updated_utc=excluded.updated_utc')
        with closing(self.connect()) as db, db:
            db.execute(statement, [clean[c] for c in cols] + [now, now])
            row = self.row(db.execute('SELECT * FROM datasets WHERE arc_path=?', (clean['arc_path'],)).fetchone())
            db.execute('INSERT INTO revisions(dataset_id,revision,saved_utc,snapshot) VALUES(?,?,?,?)',
                (row['dataset_id'], row['revision'], now, json.dumps(row, ensure_ascii=False)))
        return row

    def search(self, query='', sample='', instrument='', limit=100):
        if not isinstance(limit, int) or not 1 <= limit <= 500:
            raise ValueError('Search limit must be between 1 and 500.')
        terms, values = [], []
        if query.strip():
            value = common.label(query, 'search text').lower()
            terms.append('(' + ' OR '.join(f'instr(lower({col}), ?) > 0' for col in
                ('title','sample_id','instrument','session_id','arc_path','metadata')) + ')')
            values.extend([value]*6)
        for col, value in (('sample_id',sample),('instrument',instrument)):
            if value.strip():
                terms.append(f'instr(lower({col}), ?) > 0')
                values.append(common.label(value, 'search text').lower())
        statement = 'SELECT * FROM datasets' + (' WHERE ' + ' AND '.join(terms) if terms else '')
        statement += ' ORDER BY updated_utc DESC, dataset_id LIMIT ?'
        with closing(self.connect(readonly=True)) as db:
            return [self.row(row) for row in db.execute(statement, values + [limit])]

    def query(self, statement):
        statement = statement.strip()
        if not re.match(r'(?is)^(SELECT|WITH)\b', statement) or len(statement) > 10000:
            raise ValueError('Enter one SELECT or WITH query (up to 10,000 characters).')
        with closing(self.connect(readonly=True)) as db:
            deadline = time.monotonic() + 5
            db.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
            allowed = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE}
            def authorize(action, arg1, arg2, _db, _source):
                if action not in allowed or (action == sqlite3.SQLITE_FUNCTION and (arg2 or '').lower() == 'load_extension'):
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK
            db.set_authorizer(authorize)
            cursor = db.execute(statement)
            if cursor.description is None:
                raise ValueError('This query did not return a result table.')
            rows = cursor.fetchmany(201)
            return {'columns':[col[0] for col in cursor.description],
                    'rows':[dict(row) for row in rows[:200]], 'truncated':len(rows)>200}

    def backup(self):
        if not self.path.exists():
            raise ValueError('Initialize the SQLite catalog first.')
        folder = self.path.parent / 'backups'
        folder.mkdir(exist_ok=True)
        target = folder / ('catalog_' + datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S_%f') + '.sqlite3')
        with closing(self.connect(readonly=True)) as source, closing(sqlite3.connect(target)) as dest:
            source.backup(dest)
        return target
