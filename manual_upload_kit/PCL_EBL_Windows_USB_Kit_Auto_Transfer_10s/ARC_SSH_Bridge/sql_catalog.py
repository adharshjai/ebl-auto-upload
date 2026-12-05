"""PostgreSQL experiment metadata catalog. Never uploads or modifies ARC files."""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path, PurePosixPath
import re
import uuid

import psycopg
from psycopg import sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from local_postgres import connection_parameters

ARC_COLLECTION = '8e804f3a-5bac-4b6d-9836-bcd5b9c133ec'
SQL_EXAMPLE = """SELECT title, sample_id, instrument, arc_path, transport, location_evidence
FROM pcl_catalog.datasets
ORDER BY updated_utc DESC
LIMIT 50;"""


def label(value, field, required=False, limit=512):
    value = str(value or '').strip()
    if (required and not value) or len(value) > limit or any(ord(ch) < 32 for ch in value):
        raise ValueError(f'Enter a valid {field} (up to {limit} characters).')
    return value


def locations(path, collection_id=ARC_COLLECTION):
    """Canonicalize the ARC /projects mount and its Globus collection path."""
    path = label(path, 'ARC path', True, 4096)
    if not path.startswith('/') or '\\' in path or '..' in path.split('/'):
        raise ValueError('Use an ARC path such as /projects/pcl_photonics/run001.')
    normalized = PurePosixPath(path).as_posix()
    if normalized.startswith('/projects/'):
        arc, globus = normalized, normalized[len('/projects'):]
    elif normalized.startswith('/pcl_photonics/'):
        arc, globus = '/projects' + normalized, normalized
    else:
        raise ValueError('Use /projects/<project>/<dataset>, or /pcl_photonics/<dataset>.')
    if len(PurePosixPath(arc).parts) < 4:
        raise ValueError('Select a dataset inside the project folder.')
    collection = str(uuid.UUID(str(collection_id)))
    if collection != ARC_COLLECTION:
        raise ValueError('This local demo maps only the VT ARC Projects collection.')
    return arc, globus, collection


def validate(value):
    arc, globus, collection = locations(value.get('arc_path') or value.get('data_path', ''),
                                       value.get('collection_id') or ARC_COLLECTION)
    name = PurePosixPath(arc).name
    for suffix in ('.tar.gz', '.tar.bz2', '.tar.xz', '.zip', '.tgz'):
        if name.lower().endswith(suffix):
            name = name[:-len(suffix)]
            break
    acquired = value.get('acquired_utc')
    if acquired:
        acquired = datetime.fromisoformat(str(acquired).replace('Z', '+00:00'))
        if acquired.tzinfo is None:
            raise ValueError('Acquisition time must include its timezone, or leave it blank.')
        acquired = acquired.astimezone(timezone.utc)
    else:
        acquired = None
    metadata = value.get('metadata', {})
    if metadata is None:
        metadata = {}
    if isinstance(metadata, str):
        metadata = json.loads(metadata)
    if not isinstance(metadata, dict) or len(json.dumps(metadata, allow_nan=False)) > 65536:
        raise ValueError('Extra metadata must be a JSON object smaller than 64 KB.')
    transport = value.get('transport', 'manual')
    evidence = value.get('location_evidence', 'user_confirmed')
    if transport not in ('ssh', 'globus', 'manual', 'demo'):
        raise ValueError('Unknown upload method.')
    if evidence not in ('receipt_only', 'catalog_record_only', 'user_confirmed', 'demo_only'):
        raise ValueError('Unknown data-location evidence.')
    if transport == 'demo' and evidence != 'demo_only':
        raise ValueError('Demo data must be explicitly labeled demo_only.')
    simulation = value.get('is_simulation')
    if simulation is not None and not isinstance(simulation, bool):
        raise ValueError('is_simulation must be true, false or null (unknown).')
    return dict(dataset_id=str(uuid.uuid5(uuid.NAMESPACE_URL, collection + ':' + globus)),
        title=label(value.get('title'), 'experiment name', True),
        session_id=label(value.get('session_id') or name, 'session ID', True),
        sample_id=label(value.get('sample_id'), 'sample'),
        instrument=label(value.get('instrument'), 'instrument'), acquired_utc=acquired,
        arc_path=arc, collection_id=collection, globus_path=globus, transport=transport,
        transfer_reference=label(value.get('transfer_reference'), 'transfer reference', limit=1024),
        location_evidence=evidence, is_simulation=simulation, metadata=metadata)


def read_document(path):
    path = Path(path)
    if path.stat().st_size > 2 * 1024 * 1024:
        raise ValueError('Choose a small metadata JSON or upload receipt (up to 2 MB).')
    value = json.loads(path.read_text(encoding='utf-8-sig'))
    if not isinstance(value, dict):
        raise ValueError('Expected a metadata JSON object.')
    return value


def import_record(path):
    """Import a saved receipt. This makes no fresh remote existence/hash claim."""
    value = read_document(path)
    if value.get('kind') == 'globus-catalog-registration':
        if value.get('state') != 'INDEXED':
            raise ValueError('The saved Globus Search registration has not succeeded.')
        content = value['document']['ingest_data']['content']
        return validate(dict(title=content['title'], session_id=content['session_id'],
            sample_id=content.get('sample_id', ''), instrument=content.get('instrument', ''),
            acquired_utc=content.get('acquired_utc'), data_path=content['data_path'],
            collection_id=content['collection_id'], transport='manual',
            location_evidence='catalog_record_only', metadata={'source': 'saved_globus_search_registration',
                                                              'data_type': content.get('data_type')}))
    if value.get('status') == 'TRANSFER_SUCCEEDED' and value.get('plan', {}).get('action') == 'upload':
        plan = value['plan']
        if not value.get('steps') or any(step.get('exit_code') != 0 for step in value['steps']):
            raise ValueError('The SSH receipt does not report all commands succeeding.')
        arc = plan['uploaded_path']
        return validate(dict(title=PurePosixPath(arc).name, arc_path=arc, transport='ssh',
            location_evidence='receipt_only', transfer_reference=Path(path).parent.name,
            metadata=dict(source='saved_ssh_receipt', reported_files=plan.get('local', {}).get('files'),
                          reported_bytes=plan.get('local', {}).get('bytes'),
                          receipt_content_verified=bool(value.get('content_verified')),
                          data_type=('dir' if plan.get('local', {}).get('is_directory') is True else
                                     'file' if plan.get('local', {}).get('is_directory') is False else None))))
    if 'specification' in value:
        if value.get('state') != 'SUCCEEDED' or value.get('last_status', {}).get('status') != 'SUCCEEDED':
            raise ValueError('Only a saved successful Globus upload can be registered.')
        spec = value['specification']
        destination = spec['destination_path']
        return validate(dict(title=PurePosixPath(destination).name, data_path=destination,
            collection_id=spec['destination_collection'], transport='globus',
            location_evidence='receipt_only', transfer_reference=value['task_id'],
            metadata=dict(source='saved_globus_receipt',
                data_type='dir' if spec.get('recursive') is True else 'file' if spec.get('recursive') is False else None,
                transfer_checksum_verification_requested=bool(value['last_status'].get('verify_checksum')))))
    if 'arc_path' in value or 'data_path' in value:
        return validate(value)
    raise ValueError('Choose an experiment metadata JSON or a successful SSH/Globus receipt.')


def recent_ssh_record(storage):
    candidates = sorted((Path(storage) / 'records').glob('*/result.json'),
                        key=lambda path: path.stat().st_mtime, reverse=True)
    for path in candidates:
        try:
            value = import_record(path)
            if value['transport'] == 'ssh':
                return path, value
        except (ValueError, KeyError, OSError):
            continue
    raise ValueError('No successful SSH upload receipt found. Upload first or enter the ARC path manually.')


def safe_error(exc):
    if isinstance(exc, psycopg.Error):
        # Do not echo connection strings/passwords or SQL supplied by another user.
        if isinstance(exc, psycopg.errors.QueryCanceled):
            return 'The query exceeded the 5-second demo timeout.'
        if isinstance(exc, (psycopg.errors.ReadOnlySqlTransaction, psycopg.errors.InsufficientPrivilege)):
            return 'The SQL console uses a read-only account. Use Register data for catalog writes.'
        return 'PostgreSQL operation failed' + (f' (SQLSTATE {exc.sqlstate})' if exc.sqlstate else '') + '. Start the local demo and check its setup. If a save was interrupted, search the ARC path before retrying.'
    return str(exc)


class SQLCatalog:
    def connect(self, reader=False):
        return psycopg.connect(**connection_parameters('reader' if reader else 'app'), row_factory=dict_row)

    def status(self):
        with self.connect(reader=True) as connection:
            value = connection.execute('SELECT current_database() AS database, current_user AS role, '
                '(SELECT count(*) FROM pcl_catalog.datasets) AS records').fetchone()
        return dict(value)

    def register(self, value):
        clean = validate(value)
        columns = list(clean)
        values = [Jsonb(clean[key]) if key == 'metadata' else clean[key] for key in columns]
        updates = [sql.SQL('{} = EXCLUDED.{}').format(sql.Identifier(key), sql.Identifier(key))
                   for key in columns if key != 'dataset_id']
        statement = sql.SQL('INSERT INTO pcl_catalog.datasets ({}) VALUES ({}) '
            'ON CONFLICT (arc_path) DO UPDATE SET {}, revision = datasets.revision + 1, '
            'updated_utc = now() RETURNING *').format(
                sql.SQL(',').join(map(sql.Identifier, columns)),
                sql.SQL(',').join(sql.Placeholder() for _ in columns), sql.SQL(',').join(updates))
        with self.connect() as connection:
            connection.execute("SET LOCAL statement_timeout = '5000ms'")
            row = dict(connection.execute(statement, values).fetchone())
            snapshot = json.loads(json.dumps(row, default=str))
            connection.execute('INSERT INTO pcl_catalog.revisions(dataset_id, revision, snapshot) VALUES (%s,%s,%s)',
                               (row['dataset_id'], row['revision'], Jsonb(snapshot)))
        return row

    def search(self, query='', sample='', instrument='', limit=100):
        if not isinstance(limit, int) or not 1 <= limit <= 500:
            raise ValueError('Search limit must be between 1 and 500.')
        def pattern(value):
            value = label(value, 'search text')
            return '%' + value.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%'
        terms, values = [], []
        if query.strip():
            terms.append('(title ILIKE %s OR sample_id ILIKE %s OR instrument ILIKE %s OR '
                         'session_id ILIKE %s OR arc_path ILIKE %s OR metadata::text ILIKE %s)')
            values.extend([pattern(query)] * 6)
        for name, value in (('sample_id', sample), ('instrument', instrument)):
            if value.strip():
                terms.append(name + ' ILIKE %s')
                values.append(pattern(value))
        statement = 'SELECT * FROM pcl_catalog.datasets' + (' WHERE ' + ' AND '.join(terms) if terms else '')
        statement += ' ORDER BY updated_utc DESC, dataset_id LIMIT %s'
        values.append(limit)
        with self.connect(reader=True) as connection:
            connection.execute('SET TRANSACTION READ ONLY')
            connection.execute("SET LOCAL statement_timeout = '5000ms'")
            return [dict(row) for row in connection.execute(statement, values).fetchall()]

    def query(self, statement):
        statement = statement.strip()
        if not re.match(r'(?is)^(SELECT|WITH)\b', statement) or len(statement) > 10000:
            raise ValueError('Enter one SELECT or WITH query (up to 10,000 characters).')
        with self.connect(reader=True) as connection:
            connection.execute('SET TRANSACTION READ ONLY')
            connection.execute("SET LOCAL statement_timeout = '5000ms'")
            cursor = connection.execute(statement, prepare=True)
            if cursor.description is None:
                raise ValueError('This query did not return a result table.')
            rows = cursor.fetchmany(201)
            return dict(columns=[column.name for column in cursor.description],
                        rows=[dict(row) for row in rows[:200]], truncated=len(rows) > 200)


def demo_document():
    return dict(title='DEMO ONLY - Raman metadata example', session_id='DEMO_ONLY_run_001',
        sample_id='DEMO_SILICON', instrument='Portable Raman (demo)',
        arc_path='/projects/pcl_photonics/sql_demo/DEMO_ONLY_run_001',
        transport='demo', location_evidence='demo_only', is_simulation=True,
        metadata={'note': 'Synthetic metadata only. No file was uploaded and this ARC path is not verified.'})
