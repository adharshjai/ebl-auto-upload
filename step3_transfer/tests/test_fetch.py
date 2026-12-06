"""The other direction: list a remote folder and fetch files back, over FTP and SFTP."""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import jeol_transfer as jt  # noqa: E402
from conftest import trust  # noqa: E402

V30 = bytes(range(256)) * 40 + b"\r\n\0"   # binary, with bytes a text copy would mangle
JDF = b"JOB/W 'SQ32',4\nPATH 'a.v30'\n"     # LF, as the JEOL PC keeps it


@pytest.fixture(params=["ftp", "sftp"])
def cfg(request):
    cfg = request.getfixturevalue(f"{request.param}_cfg")
    if request.param == "sftp":
        trust(cfg)
    return cfg


@pytest.fixture
def remote(root):
    (root / "pattern" / "a.v30").write_bytes(V30)
    (root / "job" / "SQ32.jdf").write_bytes(JDF)
    (root / "job" / "SQ32.sdf").write_bytes(b"MAGAZIN 'X'\n")
    (root / "job" / "subfolder").mkdir()
    return root


def test_list_shows_files_not_folders(cfg, remote):
    folder, files = jt.list_remote(cfg, "pw", "job")
    assert folder == "/job"
    assert [(f.name, f.size) for f in files] == [("SQ32.jdf", len(JDF)), ("SQ32.sdf", 12)]
    assert all(f.mtime for f in files)


def test_fetch_byte_for_byte_with_receipt(cfg, remote, tmp_path):
    dest = tmp_path / "back"
    dest.mkdir()
    lines = []
    receipt = jt.fetch(cfg, "pw", "pattern", ["a.v30"], dest, log=lines.append)
    assert (dest / "a.v30").read_bytes() == V30
    assert receipt["direction"] == "fetch" and receipt["files"][0]["bytes"] == len(V30)
    assert json.loads(Path(receipt["receipt_path"]).read_text())["remote_folder"] == "/pattern"
    assert lines == [f"  got a.v30 ({len(V30)} bytes)"]

    receipt = jt.fetch(cfg, "pw", "job", None, dest)  # None = every file
    assert {f["name"] for f in receipt["files"]} == {"SQ32.jdf", "SQ32.sdf"}
    assert (dest / "SQ32.jdf").read_bytes() == JDF  # line endings untouched
    assert not list(dest.glob("*.part"))


def test_fetch_never_replaces_a_local_file_without_overwrite(cfg, remote, tmp_path):
    (tmp_path / "SQ32.sdf").write_bytes(b"mine")
    with pytest.raises(jt.TransferError, match="Nothing was fetched. These files are already"):
        jt.fetch(cfg, "pw", "job", ["SQ32.jdf", "SQ32.sdf"], tmp_path)
    assert (tmp_path / "SQ32.sdf").read_bytes() == b"mine" and not (tmp_path / "SQ32.jdf").exists()
    jt.fetch(cfg, "pw", "job", ["SQ32.sdf"], tmp_path, overwrite=True)
    assert (tmp_path / "SQ32.sdf").read_bytes() == b"MAGAZIN 'X'\n"


@pytest.mark.parametrize("names, why", [
    (["nope.jdf"], "not in /job"),
    (["subfolder"], "not in /job"),
    (["..", "SQ32.jdf"], "can be fetched"),
    (["../SQ32.jdf"], "can be fetched"),
    ([], "Pick at least one file"),
])
def test_fetch_refuses_bad_names_and_writes_nothing(cfg, remote, tmp_path, names, why):
    dest = tmp_path / "back"
    dest.mkdir()
    with pytest.raises(jt.TransferError, match=why):
        jt.fetch(cfg, "pw", "job", names, dest)
    assert list(dest.iterdir()) == []


def test_fetch_needs_an_existing_local_folder(cfg, remote, tmp_path):
    with pytest.raises(jt.TransferError, match="Not a folder on this PC"):
        jt.fetch(cfg, "pw", "job", ["SQ32.jdf"], tmp_path / "missing")
    with pytest.raises(jt.TransferError, match='"job" or "pattern"'):
        jt.fetch(cfg, "pw", "home", ["SQ32.jdf"], tmp_path)


def test_cli_list_and_fetch(ftp_cfg, remote, tmp_path, capsys, monkeypatch):
    config = tmp_path / "config.json"
    config.write_text(json.dumps({k: v for k, v in ftp_cfg.items()}))
    monkeypatch.setenv(jt.PASSWORD_ENV, "pw")
    assert jt.main(["--config", str(config), "list", "job"]) == 0
    assert "SQ32.jdf" in capsys.readouterr().out
    dest = tmp_path / "out"
    dest.mkdir()
    assert jt.main(["--config", str(config), "fetch", "job", str(dest)]) == 1
    assert "--all" in capsys.readouterr().err
    assert jt.main(["--config", str(config), "fetch", "job", str(dest), "--all"]) == 0
    assert sorted(p.name for p in dest.iterdir()) == ["SQ32.jdf", "SQ32.sdf"]
