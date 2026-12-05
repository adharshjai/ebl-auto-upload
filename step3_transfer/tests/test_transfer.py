"""Round trips against a local FTP server and a local SFTP server."""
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


@pytest.fixture(scope="module")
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


@pytest.fixture(scope="module")
def ftp_port(remote_root):
    # One server for the whole module: pyftpdlib's timers do not survive a second server in one process.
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


def assert_landed(root, job, receipt):
    landed = {p.name for p in root.rglob("*") if p.is_file()}
    assert landed == SENT
    assert {p.name for p in (root / "pattern").iterdir()} == {"EBL_Marker_set.v30", "SQ32_400nm_pitch.v30"}
    for name in ("EBL_Marker_set.v30", "SQ32_400nm_pitch.v30"):
        assert (root / "pattern" / name).read_bytes() == (job / name).read_bytes()
    jdf = (root / "job" / "SQ32_LSElectrode_4in_400nm_70nA.jdf").read_bytes()
    assert b"\r" not in jdf and jdf == (job / "SQ32_LSElectrode_4in_400nm_70nA.jdf").read_bytes().replace(b"\r\n", b"\n")
    assert receipt["schedule_files"] == ["SQ32_LSElectrode_4in_400nm_70nA.sdf"]
    assert receipt["files"][-1]["name"].endswith(".sdf")
    assert Path(receipt["receipt_path"]).is_file()
    assert "SQ32_LSElectrode_4in_400nm_70nA.Jobdeck" in receipt["not_sent"]


@pytest.mark.parametrize("verify", ["size", "hash"])
def test_ftp_round_trip(ftp_cfg, root, job, verify):
    assert_landed(root, job, jt.send(job, ftp_cfg, "pw", verify=verify, log=lambda *_: None))


@pytest.mark.parametrize("verify", ["size", "hash"])
def test_sftp_round_trip(sftp_cfg, root, job, verify):
    trust(sftp_cfg)
    assert_landed(root, job, jt.send(job, sftp_cfg, "pw", verify=verify, log=lambda *_: None))


@pytest.mark.parametrize("which", ["ftp", "sftp"])
def test_refuses_to_overwrite_then_overwrites(request, root, job, which):
    cfg = request.getfixturevalue(which + "_cfg")
    if which == "sftp":
        trust(cfg)
    stale = root / "job" / "SQ32_400nm_pitch.jdi"
    stale.write_text("old")
    with pytest.raises(jt.TransferError, match="already on the JEOL PC"):
        jt.send(job, cfg, "pw", log=lambda *_: None)
    assert {p.name for p in root.rglob("*") if p.is_file()} == {"SQ32_400nm_pitch.jdi"}
    jt.send(job, cfg, "pw", overwrite=True, log=lambda *_: None)
    assert stale.read_bytes() == (job / "SQ32_400nm_pitch.jdi").read_bytes()
    assert not list(root.rglob("*.part"))


def test_sftp_unknown_host_key_is_refused(sftp_cfg, job):
    sftp_cfg.pop("_host_key")
    with pytest.raises(jt.TransferError, match="trust-host"):
        jt.send(job, sftp_cfg, "pw", log=lambda *_: None)


def test_trust_host_saves_key(sftp_cfg):
    sftp_cfg.pop("_host_key")
    jt.trust_host(sftp_cfg, log=lambda *_: None, ask=lambda _: "yes")
    jt.check(sftp_cfg, "pw", log=lambda *_: None)


@pytest.mark.parametrize("which", ["ftp", "sftp"])
def test_wrong_password_and_missing_folder(request, root, which):
    cfg = request.getfixturevalue(which + "_cfg")
    if which == "sftp":
        trust(cfg)
    with pytest.raises(jt.TransferError, match="refused"):
        jt.check(cfg, "nope", log=lambda *_: None)
    with pytest.raises(jt.TransferError, match="does not exist"):
        jt.check({**cfg, "remote_job_dir": "/nowhere"}, "pw", log=lambda *_: None)


def test_probe(ftp_cfg):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        closed = s.getsockname()[1]
    result = jt.probe("127.0.0.1", ports=(ftp_cfg["port"], closed), log=lambda *_: None)
    assert result[ftp_cfg["port"]].startswith("220") and result[closed] is None


def test_plan_catches_incomplete_jobs(job, tmp_path):
    cfg = make_cfg(tmp_path, "ftp", 21)
    (job / "SQ32_400nm_pitch.v30").unlink()
    with pytest.raises(jt.TransferError, match="refers to SQ32_400nm_pitch.v30"):
        jt.build_plan(job, cfg)
    (job / "sq32_400nm_pitch.v30").write_bytes(b"x")
    with pytest.raises(jt.TransferError, match="case sensitive"):
        jt.build_plan(job, cfg)
    (job / "sq32_400nm_pitch.v30").rename(job / "SQ32_400nm_pitch.v30")
    (job / "SQ32_LSElectrode_4in_400nm_70nA.jdf").unlink()
    with pytest.raises(jt.TransferError, match="no .jdf file"):
        jt.build_plan(job, cfg)


def test_plan_rejects_bad_names(job, tmp_path):
    (job / "my pattern.v30").write_bytes(b"x")
    with pytest.raises(jt.TransferError, match="only letters"):
        jt.build_plan(job, make_cfg(tmp_path, "ftp", 21))


def test_config_validation(tmp_path):
    path = tmp_path / "c.json"
    path.write_text('{"protocol": "sftp", "host": "h", "username": "u", "remote_pattern_dir": "/p/", "remote_job_dir": "/j"}')
    cfg = jt.load_config(path)
    assert cfg["port"] == 22 and cfg["remote_pattern_dir"] == "/p"
    path.write_text('{"protocol": "sftp", "host": "h", "username": "u", "remote_pattern_dir": "p", "remote_job_dir": "/j"}')
    with pytest.raises(jt.TransferError, match="full Linux path"):
        jt.load_config(path)
    path.write_text('{"password": "x"}')
    with pytest.raises(jt.TransferError, match="unknown settings: password"):
        jt.load_config(path)
