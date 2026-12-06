"""Step 3 in a browser: a page on this PC only (127.0.0.1) that drives jeol_transfer.py,
in both directions: send a job to the JEOL PC, or fetch files back from it.

    python step3_ui.py              start it and open the browser
    python step3_ui.py --no-open    start it, print the link

The page can do what the command line does: probe, save settings, trust the SSH key,
test the login, plan and send, list and fetch. The password stays in the browser tab and in memory
for one request. It is never written to disk.
"""
from __future__ import annotations

import argparse
import json
import os
import secrets
import subprocess
import sys
import threading
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import jeol_transfer as jt

HERE = Path(__file__).resolve().parent
PAGE = HERE / "ui" / "index.html"
DEFAULT_PORT = 8733
MAX_BODY = 64 * 1024
# Settings the page may change. The rest of config.local.json is kept as it is.
EDITABLE = ("protocol", "host", "port", "username", "key_file",
            "remote_pattern_dir", "remote_job_dir", "convert_line_endings")
PICK_FOLDER = (
    "import tkinter, tkinter.filedialog as d\n"
    "r = tkinter.Tk(); r.withdraw(); r.attributes('-topmost', True)\n"
    "import sys\n"
    "print(d.askdirectory(title=sys.argv[1], mustexist=True) or '')\n"
)


class App:
    def __init__(self, config_path: Path):
        self.config_path = Path(config_path)
        self.lock = threading.Lock()
        self.browse_lock = threading.Lock()
        self.pending_keys: dict[str, object] = {}
        self.job = {"state": "idle"}

    # ------------------------------------------------------------ settings

    def raw_config(self) -> dict:
        if not self.config_path.is_file():
            return dict(jt.DEFAULTS)
        try:
            raw = json.loads(self.config_path.read_text(encoding="utf-8-sig"))
        except ValueError as exc:
            raise jt.TransferError(f"{self.config_path.name} is not valid JSON: {exc}") from None
        if not isinstance(raw, dict):
            raise jt.TransferError(f"{self.config_path.name} must hold one JSON object.")
        return {**jt.DEFAULTS, **raw}

    def config(self) -> dict:
        if not self.config_path.is_file():
            raise jt.TransferError("Fill in the JEOL PC settings and save them first.")
        return jt.load_config(self.config_path)

    def save_config(self, body: dict) -> dict:
        raw = self.raw_config()
        for key in EDITABLE:
            if key not in body:
                continue
            value = body[key]
            if key == "port":
                if value in ("", None):
                    value = None
                else:
                    try:
                        value = int(value)
                    except (TypeError, ValueError):
                        raise jt.TransferError("Port must be a number, or empty for the default.") from None
                    if not 1 <= value <= 65535:
                        raise jt.TransferError("Port must be between 1 and 65535.")
            elif key == "convert_line_endings":
                value = bool(value)
            elif key == "protocol":
                if value not in ("sftp", "ftp"):
                    raise jt.TransferError("Protocol must be sftp or ftp.")
            else:
                if not isinstance(value, str):
                    raise jt.TransferError(f"{key} must be text.")
                value = value.strip()
            raw[key] = value
        self.config_path.write_text(json.dumps(raw, indent=2) + "\n", encoding="utf-8")
        return self.state()

    def state(self) -> dict:
        out: dict = {"config_file": str(self.config_path), "password_in_env": bool(os.environ.get(jt.PASSWORD_ENV))}
        try:
            out["config"] = {k: self.raw_config()[k] for k in EDITABLE}
        except jt.TransferError as exc:
            out.update(config={k: jt.DEFAULTS[k] for k in EDITABLE}, ready=False, problem=str(exc))
            return out
        try:
            cfg = self.config()
        except jt.TransferError as exc:
            out.update(ready=False, problem=str(exc))
        else:
            out.update(ready=True, port=cfg["port"], needs_host_key=False)
            if cfg["protocol"] == "sftp":
                try:
                    out["needs_host_key"] = not jt.host_is_trusted(cfg)
                except jt.TransferError as exc:
                    out.update(ready=False, problem=str(exc))
        out["receipts"] = self.receipts()
        return out

    def receipts(self, limit: int = 8) -> list[dict]:
        try:
            folder = jt._receipts_dir(self.raw_config())
            paths = sorted(folder.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)[:limit]
        except (jt.TransferError, OSError):
            return []
        found = []
        for path in paths:
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                fetched = data.get("direction") == "fetch"
                found.append({
                    "direction": "fetch" if fetched else "send",
                    "label": Path(data["local_folder"] if fetched else data["job_folder"]).name,
                    "at_utc": data["fetched_at_utc" if fetched else "sent_at_utc"],
                    "host": data["host"],
                    "files": len(data["files"]),
                    "bytes": sum(f["bytes"] for f in data["files"]),
                    "path": str(path),
                })
            except (OSError, ValueError, KeyError, TypeError):
                continue
        return found

    def password(self, cfg: dict, body: dict) -> str | None:
        password = body.get("password") or os.environ.get(jt.PASSWORD_ENV)
        if password:
            return str(password)
        if cfg["protocol"] == "sftp" and cfg["key_file"]:
            return None
        raise jt.TransferError("Type the JEOL PC password first.")

    # ------------------------------------------------------------ actions

    def probe(self, body: dict) -> dict:
        host = str(body.get("host") or "").strip()
        if not host:
            raise jt.TransferError("Type the JEOL PC's IP address first.")
        lines: list[str] = []
        result = jt.probe(host, log=lines.append)
        ssh = (result.get(22) or "").startswith("SSH-")
        ftp = (result.get(21) or "")[:3] == "220"
        return {"lines": [line.strip() for line in lines], "suggest": "sftp" if ssh else "ftp" if ftp else None}

    def host_key(self, body: dict) -> dict:
        cfg = self.config()
        if cfg["protocol"] != "sftp":
            raise jt.TransferError("Only SFTP uses an SSH key.")
        key, fingerprint = jt.fetch_host_key(cfg)
        with self.lock:
            self.pending_keys = {fingerprint: (jt._host_entry(cfg), key)}
        return {"type": key.get_name(), "fingerprint": fingerprint, "host": cfg["host"]}

    def trust(self, body: dict) -> dict:
        cfg = self.config()
        with self.lock:
            entry, key = self.pending_keys.pop(str(body.get("fingerprint")), (None, None))
        if key is None or entry != jt._host_entry(cfg):
            raise jt.TransferError("Show the key again, then confirm it.")
        jt.save_host_key(cfg, key)
        return self.state()

    def check(self, body: dict) -> dict:
        cfg = self.config()
        lines: list[str] = []
        jt.check(cfg, self.password(cfg, body), log=lines.append)
        return {"lines": [line.strip() for line in lines]}

    def browse(self, body: dict) -> dict:
        if not self.browse_lock.acquire(blocking=False):
            raise jt.TransferError("The folder window is already open. Look behind the browser.")
        try:
            title = "Choose where fetched files go" if body.get("purpose") == "fetch" else "Choose the job folder"
            done = subprocess.run([sys.executable, "-c", PICK_FOLDER, title], capture_output=True, text=True, timeout=600)
        except (OSError, subprocess.TimeoutExpired):
            raise jt.TransferError("Could not open a folder window. Paste the folder path instead.") from None
        finally:
            self.browse_lock.release()
        if done.returncode != 0:
            raise jt.TransferError("Could not open a folder window. Paste the folder path instead.")
        return {"folder": done.stdout.strip()}

    def plan(self, body: dict) -> dict:
        cfg = self.config()
        folder = str(body.get("folder") or "").strip().strip('"')
        if not folder:
            raise jt.TransferError("Choose a job folder first.")
        items, skipped = jt.build_plan(folder, cfg)
        convert = cfg["convert_line_endings"]
        return {
            "folder": str(Path(folder).resolve()),
            "name": Path(folder).resolve().name,
            "host": cfg["host"],
            "protocol": cfg["protocol"],
            "files": [
                {"name": i.local.name, "remote": i.remote, "bytes": i.local.stat().st_size,
                 "how": "text, CRLF to LF" if i.text and convert else "text, unchanged" if i.text else "binary"}
                for i in items
            ],
            "stays": skipped,
        }

    def send(self, body: dict) -> dict:
        cfg = self.config()
        folder = str(body.get("folder") or "").strip().strip('"')
        verify = "hash" if body.get("verify") == "hash" else "size"
        overwrite = bool(body.get("overwrite"))
        password = self.password(cfg, body)
        items, _ = jt.build_plan(folder, cfg)
        return self.start("send", Path(folder).name, len(items),
                          lambda log: jt.send(folder, cfg, password, overwrite, verify, log=log))

    def list_files(self, body: dict) -> dict:
        cfg = self.config()
        which = str(body.get("which") or "")
        folder, files = jt.list_remote(cfg, self.password(cfg, body), which)
        return {"which": which, "folder": folder, "host": cfg["host"],
                "files": [{"name": f.name, "bytes": f.size, "mtime": f.mtime} for f in files]}

    def fetch(self, body: dict) -> dict:
        cfg = self.config()
        which = str(body.get("which") or "")
        jt.remote_dir(cfg, which)
        names = body.get("names")
        if not isinstance(names, list) or not names or not all(isinstance(n, str) for n in names):
            raise jt.TransferError("Pick at least one file.")
        dest = str(body.get("dest") or "").strip().strip('"')
        if not dest:
            raise jt.TransferError("Choose the folder on this PC where the files go.")
        if not Path(dest).is_dir():
            raise jt.TransferError(f"Not a folder on this PC: {dest}")
        overwrite = bool(body.get("overwrite"))
        password = self.password(cfg, body)
        return self.start("fetch", Path(dest).name, len(names),
                          lambda log: jt.fetch(cfg, password, which, names, dest, overwrite, log=log))

    def start(self, kind: str, name: str, total: int, work) -> dict:
        """Run one send or fetch in the background. Only one at a time."""
        with self.lock:
            if self.job["state"] == "running":
                raise jt.TransferError("A transfer is already running. Wait for it to finish.")
            self.job = job = {"state": "running", "kind": kind, "name": name, "total": total, "done": 0, "log": []}

        def log(line: str) -> None:
            with self.lock:
                job["log"].append(line.strip())
                job["done"] += line.lstrip().startswith(("sent ", "got "))

        def run() -> None:
            try:
                receipt = work(log)
            except jt.TransferError as exc:
                clash = str(exc).startswith(("Nothing was sent. These files", "Nothing was fetched. These files"))
                text = str(exc).replace("add --overwrite", 'tick "Replace files with the same name"')
                result = {"state": "failed", "error": text, "clash": clash}
            except Exception as exc:  # keep the page informed whatever went wrong
                result = {"state": "failed", "error": f"Unexpected problem: {exc}", "clash": False}
            else:
                result = {"state": "done", "receipt": receipt}
            with self.lock:
                job.update(result)

        threading.Thread(target=run, daemon=True).start()
        return self.job_state()

    def job_state(self) -> dict:
        with self.lock:
            return json.loads(json.dumps(self.job))


def make_handler(app: App, token: str):
    posts = {"/api/config": app.save_config, "/api/probe": app.probe, "/api/host-key": app.host_key,
             "/api/trust": app.trust, "/api/check": app.check, "/api/browse": app.browse,
             "/api/plan": app.plan, "/api/send": app.send, "/api/list": app.list_files, "/api/fetch": app.fetch}
    gets = {"/api/state": app.state, "/api/job": app.job_state}

    class Handler(BaseHTTPRequestHandler):
        server_version = "EblStep3"

        def log_message(self, *args) -> None:
            pass

        def reply(self, status: int, body: bytes, kind: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy",
                             "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
                             "connect-src 'self'; img-src data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(body)

        def json(self, data: dict, status: int = 200) -> None:
            self.reply(status, json.dumps(data).encode(), "application/json")

        def allowed(self) -> bool:
            # Only this PC, only this browser tab: the Host check stops DNS rebinding, the key stops other pages.
            port = self.server.server_address[1]
            if self.headers.get("Host") not in (f"127.0.0.1:{port}", f"localhost:{port}"):
                return False
            return secrets.compare_digest(self.headers.get("X-Step3-Key", ""), token)

        def call(self, fn, *args) -> None:
            try:
                self.json(fn(*args))
            except jt.TransferError as exc:
                self.json({"error": str(exc)}, 400)
            except (OSError, EOFError) as exc:
                self.json({"error": str(exc)}, 400)

        def do_GET(self) -> None:
            url = urlparse(self.path)
            if url.path == "/":
                port = self.server.server_address[1]
                key = parse_qs(url.query).get("k", [""])[0]
                if self.headers.get("Host") not in (f"127.0.0.1:{port}", f"localhost:{port}") \
                        or not secrets.compare_digest(key, token):
                    self.reply(403, b"Open the link that the Step 3 window printed.", "text/plain; charset=utf-8")
                    return
                self.reply(200, PAGE.read_bytes(), "text/html; charset=utf-8")
            elif url.path in gets and self.allowed():
                self.call(gets[url.path])
            else:
                self.reply(HTTPStatus.NOT_FOUND, b"Not found.", "text/plain; charset=utf-8")

        def do_POST(self) -> None:
            fn = posts.get(urlparse(self.path).path)
            if fn is None or not self.allowed():
                self.reply(HTTPStatus.NOT_FOUND, b"Not found.", "text/plain; charset=utf-8")
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
                if not 0 <= length <= MAX_BODY or self.headers.get("Content-Type") != "application/json":
                    raise ValueError
                body = json.loads(self.rfile.read(length) or b"{}")
                if not isinstance(body, dict):
                    raise ValueError
            except ValueError:
                self.json({"error": "Bad request."}, 400)
                return
            self.call(fn, body)

    return Handler


def serve(config_path: Path = jt.DEFAULT_CONFIG, port: int = DEFAULT_PORT):
    """Start the server. Returns (server, link). The caller runs server.serve_forever()."""
    token = secrets.token_urlsafe(24)
    handler = make_handler(App(config_path), token)
    try:
        server = ThreadingHTTPServer(("127.0.0.1", port), handler)
    except OSError:
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    server.daemon_threads = True
    return server, f"http://127.0.0.1:{server.server_address[1]}/?k={token}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Step 3 in a browser, on this PC only.")
    parser.add_argument("--config", default=str(jt.DEFAULT_CONFIG))
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--no-open", action="store_true", help="print the link, do not open the browser")
    args = parser.parse_args(argv)
    server, link = serve(Path(args.config), args.port)
    print("Step 3 page (this PC only):")
    print(f"  {link}")
    print("Keep this window open. Press Ctrl+C to stop. Do not share the link.")
    if not args.no_open:
        webbrowser.open(link)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("Stopped.")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
