"""The browser page's local server: who may call it, and a full plan + send through it."""
import json
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import step3_ui  # noqa: E402
from test_transfer import SENT, ftp_cfg, ftp_port, job, remote_root, root  # noqa: E402,F401


@pytest.fixture
def ui(tmp_path):
    server, link = step3_ui.serve(tmp_path / "config.local.json", 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base, key = link.split("/?k=")

    def call(path, body=None, key=key, host=None):
        req = urllib.request.Request(base + path, headers={"X-Step3-Key": key})
        if body is not None:
            req.data = json.dumps(body).encode()
            req.add_header("Content-Type", "application/json")
        if host:
            req.add_header("Host", host)
        try:
            with urllib.request.urlopen(req, timeout=10) as res:
                return res.status, json.loads(res.read())
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            return exc.code, json.loads(raw) if raw[:1] == b"{" else raw.decode()

    call.link = link
    yield call
    server.shutdown()
    server.server_close()


def test_page_and_api_need_the_key(ui):
    assert urllib.request.urlopen(ui.link, timeout=10).status == 200
    with pytest.raises(urllib.error.HTTPError) as err:
        urllib.request.urlopen(ui.link.split("?")[0], timeout=10)
    assert err.value.code == 403
    assert ui("/api/state", key="wrong")[0] == 404
    assert ui("/api/state", host="evil.example:80")[0] == 404
    assert ui("/api/plan", {"folder": "x"}, key="wrong")[0] == 404
    status, state = ui("/api/state")
    assert status == 200 and state["ready"] is False


def test_save_settings_keeps_other_keys_and_rejects_bad_values(ui, tmp_path):
    (tmp_path / "config.local.json").write_text(json.dumps({"timeout_seconds": 7}))
    assert ui("/api/config", {"port": "abc"})[0] == 400
    assert ui("/api/config", {"protocol": "telnet"})[0] == 400
    status, state = ui("/api/config", {"protocol": "ftp", "host": " 10.0.0.5 ", "port": "", "username": "eb0",
                                       "remote_pattern_dir": "/p", "remote_job_dir": "/j", "password": "nope"})
    assert status == 200 and state["ready"] and state["port"] == 21
    saved = json.loads((tmp_path / "config.local.json").read_text())
    assert saved["host"] == "10.0.0.5" and saved["timeout_seconds"] == 7 and "password" not in saved


def test_plan_then_send_through_the_page(ui, ftp_cfg, job, root, tmp_path):
    (tmp_path / "config.local.json").write_text(json.dumps(ftp_cfg))
    status, plan = ui("/api/plan", {"folder": str(job)})
    assert status == 200 and {f["name"] for f in plan["files"]} == SENT and plan["files"][-1]["name"].endswith(".sdf")
    assert ui("/api/send", {"folder": str(job)})[1]["error"] == "Type the JEOL PC password first."
    assert not any(p.is_file() for p in root.rglob("*"))

    def run(body):
        assert ui("/api/send", {"folder": str(job), "password": "pw", **body})[0] == 200
        for _ in range(100):
            state = ui("/api/job")[1]
            if state["state"] != "running":
                return state
            time.sleep(0.05)
        raise AssertionError("send did not finish")

    done = run({})
    assert done["state"] == "done" and done["sent"] == done["total"] == 6
    assert {p.name for p in root.rglob("*") if p.is_file()} == SENT
    clash = run({})
    assert clash["state"] == "failed" and clash["clash"] and "--overwrite" not in clash["error"]
    assert run({"overwrite": True, "verify": "hash"})["receipt"]["verified_by"] == "hash"
    assert ui("/api/state")[1]["receipts"][0]["job"] == "myjob"
    assert "pw" not in (tmp_path / "config.local.json").read_text()
