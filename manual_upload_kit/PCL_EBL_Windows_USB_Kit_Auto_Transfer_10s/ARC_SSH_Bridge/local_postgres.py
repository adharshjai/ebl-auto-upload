"""Private, loopback-only PostgreSQL demo. No database/network work on import.

Database files and credentials live outside OneDrive and are never packaged.
Setup/start/stop are explicit CLI actions, not Windows services or auto-start tasks.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import platform
import secrets
import shutil
import socket
import stat
import subprocess
import sys
import urllib.request
import zipfile

ROOT = Path(__file__).resolve().parent
DOWNLOAD = 'https://get.enterprisedb.com/postgresql/postgresql-17.12-2-windows-x64-binaries.zip'
DOWNLOAD_PAGE = 'https://www.enterprisedb.com/download-postgresql-binaries'
PORT = 55432


def runtime_root():
    if os.name == 'nt':
        return Path(os.environ['LOCALAPPDATA']) / 'PCL_SQL_Demo'
    if sys.platform == 'darwin':
        return Path.home() / 'Library/Application Support/PCL_SQL_Demo'
    return Path.home() / '.local/share/PCL_SQL_Demo'


def config_path():
    return runtime_root() / 'connection.json'


def private_directory(path):
    path.mkdir(parents=True, exist_ok=True)
    if os.name == 'nt':
        result = subprocess.run(['whoami', '/user', '/fo', 'csv', '/nh'],
                                capture_output=True, text=True, check=True)
        sid = next(csv.reader(io.StringIO(result.stdout.strip())))[1]
        subprocess.run(['icacls', str(path), '/inheritance:r', '/grant:r',
                        '*' + sid + ':(OI)(CI)F', '*S-1-5-18:(OI)(CI)F'],
                       capture_output=True, check=True)
    else:
        path.chmod(0o700)


def write_private(path, content):
    # Only private runtime files, never the source workspace or shared OneDrive.
    with path.open('x', encoding='utf-8') as handle:
        handle.write(content)
    if os.name != 'nt':
        path.chmod(0o600)


def read_config():
    cfg = json.loads(config_path().read_text(encoding='utf-8'))
    if cfg.get('kind') != 'pcl-local-postgres-v1' or cfg.get('host') != '127.0.0.1':
        raise ValueError('This launcher only supports its own loopback-only demo database.')
    if cfg.get('port') != PORT or cfg.get('database') != 'pcl_catalog_demo':
        raise ValueError('Unexpected local database configuration; no service was changed.')
    return cfg


def connection_parameters(role='app', database=None):
    cfg = read_config()
    if role not in ('admin', 'app', 'reader'):
        raise ValueError('Unknown local demo role')
    return dict(host=cfg['host'], port=cfg['port'], dbname=database or cfg['database'],
                user=cfg[role]['user'], password=cfg[role]['password'], connect_timeout=5,
                application_name='PCL_SQL_Demo', sslmode='disable')


def binary(name):
    path = runtime_root() / 'runtime/pgsql/bin' / (name + '.exe' if os.name == 'nt' else name)
    if path.is_file():
        return path
    found = shutil.which(name)
    if found:
        return Path(found)
    raise RuntimeError('PostgreSQL tools missing. Run Setup_SQL_Demo first; on Mac install PostgreSQL and put its bin directory on PATH.')


def run_tool(name, args, **kwargs):
    kwargs.setdefault('timeout', 60)
    if os.name == 'nt':
        kwargs.setdefault('creationflags', subprocess.CREATE_NO_WINDOW)
    # A background Windows postgres can inherit pipe handles from pg_ctl.
    # Use no pipes on start; the server writes to its explicit -l log instead.
    streams = (dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
               if name == 'pg_ctl' and args[0] == 'start' else dict(capture_output=True))
    return subprocess.run([str(binary(name)), *map(str, args)], **streams,
                          text=True, encoding='utf-8', errors='replace', **kwargs)


def install_windows():
    if os.name != 'nt':
        for name in ('initdb', 'pg_ctl', 'psql', 'pg_dump'):
            binary(name)
        return
    if platform.machine().lower() not in ('amd64', 'x86_64'):
        raise RuntimeError('The portable download supports Windows x86-64 only.')
    root = runtime_root()
    marker = root / 'runtime/installed.json'
    if marker.is_file() and (root / 'runtime/pgsql/bin/postgres.exe').is_file():
        return
    cache = root / 'cache'
    cache.mkdir(exist_ok=True)
    archive = cache / 'postgresql-17.12-2-windows-x64-binaries.zip'
    if not archive.is_file():
        partial = archive.with_suffix('.download')
        print('Downloading PostgreSQL from the official vendor (about 369 MB)...', flush=True)
        digest, received, announced = hashlib.sha256(), 0, 0
        with urllib.request.urlopen(DOWNLOAD, timeout=60) as response, partial.open('wb') as output:
            if not response.url.startswith('https://get.enterprisedb.com/'):
                raise RuntimeError('Unexpected download destination')
            while chunk := response.read(1024 * 1024):
                output.write(chunk)
                digest.update(chunk)
                received += len(chunk)
                if received - announced >= 32 * 1024 * 1024:
                    print(f'Downloaded {received // (1024 * 1024)} MB', flush=True)
                    announced = received
        with zipfile.ZipFile(partial) as package:
            if package.testzip():
                raise RuntimeError('Downloaded ZIP failed its integrity check.')
        partial.replace(archive)
    destination = root / 'runtime'
    destination.mkdir(exist_ok=True)
    print('Extracting database tools...', flush=True)
    with zipfile.ZipFile(archive) as package:
        for member in package.infolist():
            path = PurePosixPath(member.filename)
            if path.is_absolute() or '..' in path.parts or stat.S_ISLNK(member.external_attr >> 16):
                raise RuntimeError('Unsafe binary archive member')
            if len(path.parts) >= 2 and path.parts[0] == 'pgsql' and path.parts[1] in ('bin', 'lib', 'share'):
                package.extract(member, destination)
    with archive.open('rb') as handle:
        fingerprint = hashlib.file_digest(handle, 'sha256').hexdigest()
    marker.write_text(json.dumps(dict(url=DOWNLOAD, source_page=DOWNLOAD_PAGE,
                      sha256=fingerprint,
                      checksum_note='Local fingerprint; vendor page did not publish a checksum.')), encoding='utf-8')


def setup():
    root = runtime_root()
    private_directory(root)
    install_windows()
    if not config_path().exists():
        cfg = dict(kind='pcl-local-postgres-v1', host='127.0.0.1', port=PORT,
                   database='pcl_catalog_demo')
        for role, user in (('admin', 'pcl_demo_admin'), ('app', 'pcl_demo_app'), ('reader', 'pcl_demo_reader')):
            cfg[role] = dict(user=user, password=secrets.token_urlsafe(36))
        write_private(config_path(), json.dumps(cfg, indent=2))
    cfg = read_config()
    data = root / 'data'
    if not (data / 'PG_VERSION').is_file():
        if data.exists() and any(data.iterdir()):
            raise RuntimeError('An incomplete data directory exists. It was preserved; inspect it before retrying.')
        password_file = root / ('init-password-' + secrets.token_hex(8))
        write_private(password_file, cfg['admin']['password'] + '\n')
        try:
            result = run_tool('initdb', ['-D', data, '-U', cfg['admin']['user'], '--encoding=UTF8',
                              '--locale=C', '--auth-host=scram-sha-256', '--auth-local=scram-sha-256',
                              '--pwfile', password_file], timeout=180)
            if result.returncode:
                raise RuntimeError('Database initialization failed: ' + result.stderr[-1800:])
        finally:
            password_file.unlink(missing_ok=True)
        with (data / 'postgresql.conf').open('a', encoding='utf-8') as handle:
            handle.write("\n# PCL local demo: no remote connections.\nlisten_addresses = '127.0.0.1'\n"
                         f"port = {PORT}\npassword_encryption = 'scram-sha-256'\n")
    start()
    import psycopg
    from psycopg import sql
    with psycopg.connect(**connection_parameters('admin', 'postgres'), autocommit=True) as connection:
        for role in ('app', 'reader'):
            user = cfg[role]['user']
            if not connection.execute('SELECT 1 FROM pg_roles WHERE rolname=%s', (user,)).fetchone():
                connection.execute(sql.SQL('CREATE ROLE {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD {}').format(
                    sql.Identifier(user), sql.Literal(cfg[role]['password'])))
        if not connection.execute('SELECT 1 FROM pg_database WHERE datname=%s', (cfg['database'],)).fetchone():
            connection.execute(sql.SQL('CREATE DATABASE {}').format(sql.Identifier(cfg['database'])))
        connection.execute(sql.SQL('REVOKE ALL ON DATABASE {} FROM PUBLIC').format(sql.Identifier(cfg['database'])))
        connection.execute(sql.SQL('GRANT CONNECT ON DATABASE {} TO pcl_demo_app, pcl_demo_reader').format(
                           sql.Identifier(cfg['database'])))
    with psycopg.connect(**connection_parameters('admin')) as connection:
        connection.execute((ROOT / 'sql_schema.sql').read_text(encoding='utf-8'))
        connection.execute('REVOKE CREATE ON SCHEMA public FROM PUBLIC')
    print('Local PostgreSQL ready: 127.0.0.1:' + str(PORT) + '/pcl_catalog_demo', flush=True)
    print('Private database files: ' + str(data), flush=True)


def start():
    read_config()
    data = runtime_root() / 'data'
    if not (data / 'PG_VERSION').is_file():
        raise RuntimeError('Run Setup_SQL_Demo first.')
    status = run_tool('pg_ctl', ['status', '-D', data])
    if status.returncode == 0:
        return
    with socket.socket() as probe:
        try:
            probe.bind(('127.0.0.1', PORT))
        except OSError:
            raise RuntimeError(f'Port {PORT} is in use. The existing service was not changed.') from None
    result = run_tool('pg_ctl', ['start', '-D', data, '-l', runtime_root() / 'postgres.log', '-w', '-t', '30'])
    if result.returncode:
        raise RuntimeError('Could not start the local database. Inspect the private postgres.log. ' + (result.stderr or '')[-600:])


def stop():
    read_config()
    result = run_tool('pg_ctl', ['stop', '-D', runtime_root() / 'data', '-m', 'fast', '-w'])
    if result.returncode:
        raise RuntimeError('Could not stop the demo database: ' + result.stderr[-600:])
    print('Local PostgreSQL stopped. Stored records are preserved.')


def backup(target=None):
    from datetime import datetime
    path = Path(target) if target else runtime_root() / 'backups' / ('catalog_' + datetime.now().strftime('%Y%m%d_%H%M%S') + '.dump')
    if path.exists():
        raise ValueError('Backup file already exists; choose a new filename.')
    path.parent.mkdir(parents=True, exist_ok=True)
    cfg = read_config()
    environment = dict(os.environ, PGPASSWORD=cfg['app']['password'])
    result = run_tool('pg_dump', ['-h', cfg['host'], '-p', cfg['port'], '-U', cfg['app']['user'],
                      '-d', cfg['database'], '--format=custom', '--no-owner', '--file', path], env=environment)
    if result.returncode:
        raise RuntimeError('Backup failed: ' + result.stderr[-900:])
    return path


def shell():
    cfg = read_config()
    environment = dict(os.environ, PGPASSWORD=cfg['reader']['password'])
    return subprocess.call([str(binary('psql')), '-h', cfg['host'], '-p', str(cfg['port']),
                           '-U', cfg['reader']['user'], '-d', cfg['database']], env=environment)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('setup', 'start', 'stop', 'status', 'backup', 'shell'))
    args = parser.parse_args()
    if args.action == 'setup':
        setup()
    elif args.action == 'start':
        start()
        print('Local PostgreSQL is running (loopback only).')
    elif args.action == 'stop':
        stop()
    elif args.action == 'backup':
        print(backup())
    elif args.action == 'shell':
        start()
        raise SystemExit(shell())
    else:
        read_config()
        result = run_tool('pg_ctl', ['status', '-D', runtime_root() / 'data'])
        print('Running' if result.returncode == 0 else 'Stopped')


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1)
