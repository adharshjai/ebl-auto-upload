"""Round trips against a local FTP server and a local SFTP server (see conftest.py)."""
import socket
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import jeol_transfer as jt  # noqa: E402
from conftest import SENT, make_cfg, trust  # noqa: E402,F401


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
