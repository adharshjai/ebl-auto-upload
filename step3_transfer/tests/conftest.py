"""Shared test servers: one local FTP server for the whole session, and a local SFTP server per test."""
import os
import shutil
import socket
import sys
import threading
from pathlib import Path

import paramiko
import pytest
from pyftpdlib.authorizers import DummyAuthorizer
from pyftpdlib.handlers import FTPHandler
from pyftpdlib.servers import ThreadedFTPServer

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import jeol_transfer as jt  # noqa: E402

EXAMPLE = Path(__file__).resolve().parents[2] / "example_data" / "70nA_32SQ_design_20250205"
SENT = {"EBL_Marker_set.v30", "SQ32_400nm_pitch.v30", "EBL_Marker_set.jdi", "SQ32_400nm_pitch.jdi",
        "SQ32_LSElectrode_4in_400nm_70nA.jdf", "SQ32_LSElectrode_4in_400nm_70nA.sdf"}


def make_cfg(tmp_path, protocol, port):
    return {**jt.DEFAULTS, "protocol": protocol, "host": "127.0.0.1", "port": port, "username": "eb0",
            "remote_pattern_dir": "/pattern", "remote_job_dir": "/job", "receipts_dir": str(tmp_path / "receipts"),
            "timeout_seconds": 10}


@pytest.fixture(scope="session")
def remote_root(tmp_path_factory):
    return tmp_path_factory.mktemp("remote")


@pytest.fixture
def root(remote_root):
    for name in ("pattern", "job"):
        shutil.rmtree(remote_root / name, ignore_errors=True)
        (remote_root / name).mkdir()
    return remote_root


@pytest.fixture
def job(tmp_path):
    return Path(shutil.copytree(EXAMPLE, tmp_path / "myjob"))


@pytest.fixture(scope="session")
def ftp_port(remote_root):
    # One server for the whole session: pyftpdlib's timers do not survive a second server in one process.
    auth = DummyAuthorizer()
    auth.add_user("eb0", "pw", str(remote_root), perm="elradfmw")
    handler = type("H", (FTPHandler,), {"authorizer": auth, "auth_failed_timeout": 0.2})
    server = ThreadedFTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.address[1]
    server.close_all()


@pytest.fixture
def ftp_cfg(tmp_path, root, ftp_port):
    return make_cfg(tmp_path, "ftp", ftp_port)


class _Auth(paramiko.ServerInterface):
    def check_auth_password(self, username, password):
        return paramiko.AUTH_SUCCESSFUL if (username, password) == ("eb0", "pw") else paramiko.AUTH_FAILED

    def get_allowed_auths(self, username):
        return "password"

    def check_channel_request(self, kind, chanid):
        return paramiko.OPEN_SUCCEEDED


class _Handle(paramiko.SFTPHandle):
    def stat(self):
        return paramiko.SFTPAttributes.from_stat(os.fstat(self.readfile.fileno()))


class _Files(paramiko.SFTPServerInterface):
    ROOT = ""

    def _p(self, path):
        return self.ROOT + self.canonicalize(path)

    def _try(self, fn, *args):
        try:
            fn(*args)
        except OSError as exc:
            return paramiko.SFTPServer.convert_errno(exc.errno)
        return paramiko.SFTP_OK

    def stat(self, path):
        try:
            return paramiko.SFTPAttributes.from_stat(os.stat(self._p(path)))
        except OSError as exc:
            return paramiko.SFTPServer.convert_errno(exc.errno)

    lstat = stat

    def list_folder(self, path):
        return [paramiko.SFTPAttributes.from_stat(os.stat(os.path.join(self._p(path), n)), n)
                for n in os.listdir(self._p(path))]

    def open(self, path, flags, attr):
        try:
            fd = os.open(self._p(path), flags | getattr(os, "O_BINARY", 0), 0o644)
        except OSError as exc:
            return paramiko.SFTPServer.convert_errno(exc.errno)
        fobj = os.fdopen(fd, "wb" if flags & os.O_WRONLY else "r+b" if flags & os.O_RDWR else "rb")
        handle = _Handle(flags)
        handle.readfile = handle.writefile = fobj
        return handle

    def remove(self, path):
        return self._try(os.remove, self._p(path))

    def rename(self, old, new):
        if os.path.exists(self._p(new)):
            return paramiko.SFTP_FAILURE
        return self._try(os.rename, self._p(old), self._p(new))


@pytest.fixture
def sftp_cfg(tmp_path, root, monkeypatch):
    host_key = paramiko.RSAKey.generate(2048)
    files = type("F", (_Files,), {"ROOT": str(root)})
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(5)
    transports = []

    def serve():
        while True:
            try:
                conn, _ = listener.accept()
            except OSError:
                return
            transport = paramiko.Transport(conn)
            transport.add_server_key(host_key)
            transport.set_subsystem_handler("sftp", paramiko.SFTPServer, files)
            transports.append(transport)
            try:
                transport.start_server(server=_Auth())
            except (paramiko.SSHException, EOFError, OSError):
                pass  # a client that only fetched the host key and left

    threading.Thread(target=serve, daemon=True).start()
    cfg = make_cfg(tmp_path, "sftp", listener.getsockname()[1])
    known = tmp_path / "known_hosts"
    monkeypatch.setattr(jt, "KNOWN_HOSTS", known)
    cfg["_host_key"] = host_key
    yield cfg
    listener.close()
    for transport in transports:
        transport.close()


def trust(cfg):
    keys = paramiko.HostKeys()
    key = cfg.pop("_host_key")
    keys.add(jt._host_entry(cfg), key.get_name(), key)
    keys.save(str(jt.KNOWN_HOSTS))
