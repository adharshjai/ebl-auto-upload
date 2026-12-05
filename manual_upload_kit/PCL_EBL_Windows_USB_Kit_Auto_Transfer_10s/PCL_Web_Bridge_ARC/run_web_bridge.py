"""Local PCL Web Bridge with optional folder watching for the desktop launcher."""
from __future__ import annotations
import argparse
from contextlib import closing
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import sqlite3
import threading
from urllib.parse import parse_qs, urlsplit
import webbrowser

from Auto_Transfer import auto_transfer
from bridge_service import BridgeService, json_safe, user_error

STATIC = Path(__file__).resolve().parent / "static"
ASSETS = {"/": ("index.html", "text/html; charset=utf-8"),
          "/app.js": ("app.js", "application/javascript; charset=utf-8"),
          "/styles.css": ("styles.css", "text/css; charset=utf-8")}


class LocalServer(ThreadingHTTPServer):
    daemon_threads = True
    def __init__(self, port=0, service=None):
        super().__init__(("127.0.0.1", port), Handler)
        self.service = service or BridgeService()
        self.session_key = secrets.token_urlsafe(32)
        self.origin = f"http://127.0.0.1:{self.server_port}"


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"
    def log_message(self, *_):
        pass  # Never log session headers, URLs, metadata or credentials.

    def send(self, code, body, mime="application/json; charset=utf-8"):
        if not isinstance(body, bytes):
            body = json.dumps(json_safe(body), ensure_ascii=True).encode()
        self.send_response(code)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'; object-src 'none'")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def guards(self, api=False, write=False):
        if self.headers.get("Host") != self.server.origin.removeprefix("http://"):
            self.send(403, {"error": "Local Host check failed."})
            return False
        if self.client_address[0] != "127.0.0.1":
            self.send(403, {"error": "Loopback clients only."})
            return False
        if api and not hmac.compare_digest(self.headers.get("X-PCL-Key", ""), self.server.session_key):
            self.send(401, {"error": "Open the private Local URL printed by the launcher. The session key is missing/expired."})
            return False
        if write and self.headers.get("Origin") != self.server.origin:
            self.send(403, {"error": "Same-origin requests only."})
            return False
        return True

    def do_GET(self):
        parsed = urlsplit(self.path)
        if not self.guards(api=parsed.path.startswith("/api/")):
            return
        try:
            if parsed.path in ASSETS:
                name, mime = ASSETS[parsed.path]
                return self.send(200, (STATIC / name).read_bytes(), mime)
            if parsed.path == "/api/state":
                return self.send(200, self.server.service.snapshot())
            if parsed.path == "/api/watcher":
                return self.send(200, self.server.service.watcher_state())
            if parsed.path == "/api/auto-transfer-status":
                watcher = self.server.service.watcher
                status = watcher.snapshot() if watcher else {}
                active = status.get("transfer_active")
                if active is None:
                    active = any(job.get("stage") in ("SUBMITTING", "ACTIVE") for job in status.get("recent", ()))
                return self.send(200, {"transfer_active": active})
            if parsed.path == "/api/job":
                ident = parse_qs(parsed.query).get("id", [""])[0]
                return self.send(200, self.server.service.job(ident))
            self.send(404, {"error": "Not found."})
        except ValueError as exc:
            self.send(400, {"error": str(exc)})
        except Exception:
            self.send(500, {"error": "Local request failed. No remote success has been assumed."})

    def do_POST(self):
        if not self.guards(api=True, write=True):
            return
        if self.path != "/api/action":
            return self.send(404, {"error": "Not found."})
        if self.headers.get("Transfer-Encoding") or self.headers.get_content_type() != "application/json":
            return self.send(415, {"error": "Use a bounded JSON request."})
        try:
            count = int(self.headers.get("Content-Length", "0"))
            if not 0 < count <= 1024 * 1024:
                return self.send(413, {"error": "Request must be between 1 byte and 1 MB."})
            value = json.loads(self.rfile.read(count), parse_constant=lambda _: (_ for _ in ()).throw(ValueError("Invalid JSON number")))
            if not isinstance(value, dict) or not isinstance(value.get("args", {}), dict):
                raise ValueError("Expected an action and arguments object.")
            ident = self.server.service.submit(value.get("action"), value.get("args", {}))
            self.send(202, {"job_id": ident})
        except (ValueError, TypeError) as exc:
            self.send(400, {"error": str(exc)})
        except Exception:
            self.send(500, {"error": "Action could not be queued."})

    def do_OPTIONS(self):
        self.send(403, {"error": "Cross-origin access is disabled."})

    def setup(self):
        super().setup()
        self.connection.settimeout(15)


class FolderWatcher:
    def __init__(self, config_path):
        self.config_path = Path(config_path)
        self.stop_event = threading.Event()
        self.wake = threading.Event()
        self.changed = threading.Condition()
        self.thread = None
        self.request = None
        self.switch_error = None
        self.switched = False
        self.info = dict(state="stopped", detail="Folder monitoring is stopped.", path="",
                         destination="", recent=[], baseline_count=0, interval_seconds=None,
                         quiet_seconds=None, detection="folders")

    def snapshot(self):
        with self.changed:
            snapshot = dict(self.info)
        if snapshot["state"] != "running" or not snapshot["path"]:
            return dict(snapshot, transfer_active=False)
        # The worker commits SUBMITTING before contacting Globus. Read that
        # transition even while a slow request is holding up its next report.
        try:
            journal = auto_transfer.state_for(Path(snapshot["path"]).resolve()) / "jobs.sqlite3"
            with closing(sqlite3.connect(journal.as_uri() + "?mode=ro", uri=True, timeout=0.1)) as db:
                snapshot["transfer_active"] = db.execute(
                    "SELECT 1 FROM jobs WHERE stage IN ('SUBMITTING','ACTIVE') LIMIT 1"
                ).fetchone() is not None
        except (sqlite3.Error, OSError, KeyError):
            pass  # The most recent worker report is still available in snapshot["recent"].
        return snapshot

    def load_config(self):
        config = json.loads(self.config_path.read_text(encoding="utf-8-sig"))
        self.info.update(path=config["inbox"], destination=config["destination_folder"],
                         interval_seconds=config.get("interval_seconds", 15),
                         quiet_seconds=config.get("quiet_seconds", 120),
                         detection=config.get("detection", "markers"))
        return config

    def report(self, detail, db, baseline_count):
        recent = auto_transfer.recent_jobs(db)
        with self.changed:
            if not recent and self.info["detection"] == "folders" and detail in (
                    "Scanning for new folders.", "Monitoring for new folders."):
                detail = f"Waiting for a new subfolder. Existing folders skipped: {baseline_count}."
            self.info.update(state="running", detail=detail, recent=recent, baseline_count=baseline_count)
            self.changed.notify_all()

    def start(self):
        with self.changed:
            if self.stop_event.is_set() or (self.thread and self.thread.is_alive()):
                return
            self.info.update(state="starting", detail="Starting folder monitoring.")
            self.thread = threading.Thread(target=self.run, name="pcl-folder-watch", daemon=True)
            self.thread.start()

    def run(self):
        try:
            while not self.stop_event.is_set():
                with self.changed:
                    self.switched = False
                    self.load_config()
                auto_transfer.main(["watch", "--config", str(self.config_path)],
                                   stop_event=self.stop_event, controller=self)
                if not self.switched:
                    break
            with self.changed:
                self.info.update(state="stopped", detail="Folder monitoring is stopped.")
        except Exception as exc:
            with self.changed:
                self.info.update(state="error", detail=user_error(exc))
            print(f"Folder watching stopped: {exc}. The web interface is still available.", flush=True)
        finally:
            with self.changed:
                if self.request:
                    self.switch_error = "The watcher stopped before changing folders."
                    self.request = None
                self.changed.notify_all()

    def wait(self, interval):
        self.wake.wait(interval)
        self.wake.clear()

    def close(self):
        with self.changed:
            self.stop_event.set()
            self.wake.set()
            thread = self.thread
        if thread:
            thread.join(timeout=3)

    def persist_selection(self, chosen, config):
        # Validate the route, lock and initialize the new baseline before publishing
        # the config. If the directory is busy or inaccessible the old watch continues.
        from Auto_Transfer.live_globus import LiveBackend
        state = auto_transfer.state_for(chosen)
        state.mkdir(parents=True, exist_ok=True)
        backend = LiveBackend(config, state)
        try:
            with auto_transfer.worker_lock(state), closing(auto_transfer.open_journal(state, chosen, backend.identity)) as db:
                if config.get("detection", "markers") == "folders":
                    auto_transfer.baseline(db, chosen)
                auto_transfer.save_watch_path(self.config_path, config, chosen)
        finally:
            backend.close()
        self.info.update(path=str(chosen), state="starting", detail="Starting monitoring for the selected folder.",
                         recent=[], baseline_count=0)

    @staticmethod
    def check_pending(db, inbox, config):
        pending = db.execute("SELECT folder FROM jobs WHERE stage NOT IN ('DONE','FAILED','REVIEW') LIMIT 1").fetchone()
        if pending:
            raise ValueError(f"Finish the pending upload for {pending[0]} before switching folders.")
        # Check actual children, including a folder dropped since the last scan.
        # A removed, half-copied folder has no pending work and must not block a switch.
        if config.get("detection", "markers") == "folders" and inbox.is_dir():
            known = {os.path.normcase(r[0]) for r in db.execute("SELECT folder FROM jobs")}
            known.update(r[0] for r in db.execute("SELECT name FROM watched_folders WHERE signature IS NULL"))
            for path in auto_transfer.child_folders(inbox):
                if os.path.normcase(path.name) not in known:
                    raise ValueError(f"Waiting for {path.name}. Let its upload finish before switching folders.")
        if config.get("detection", "markers") == "markers" and inbox.is_dir():
            known = {os.path.normcase(r[0]) for r in db.execute("SELECT folder FROM jobs")}
            for marker in inbox.glob("*" + auto_transfer.MARKER_SUFFIX):
                if os.path.normcase(marker.name[:-len(auto_transfer.MARKER_SUFFIX)]) not in known:
                    raise ValueError(f"Finish processing {marker.name} before switching folders.")

    def apply_requested_change(self, db, inbox, config):
        # The worker owns the current journal and calls this only between scans.
        with self.changed:
            if self.request is None or self.stop_event.is_set():
                return False
            try:
                self.check_pending(db, inbox, config)
                self.persist_selection(self.request, config)
                self.switched = True
            except Exception as exc:
                self.switch_error = user_error(exc)
            finally:
                self.request = None
                self.changed.notify_all()
            return self.switched

    def choose(self, path):
        if not path:
            return dict(message="Watch folder selection canceled.")
        chosen = auto_transfer.watch_path(path)
        with self.changed:
            if self.stop_event.is_set():
                raise ValueError("The Bridge is closing.")
            if self.request:
                raise ValueError("Another folder change is already in progress.")
            config = json.loads(self.config_path.read_text(encoding="utf-8-sig"))
            previous = Path(config["inbox"])
            if self.thread and self.thread.is_alive():
                if chosen == previous:
                    return dict(message="This folder is already selected.")
                self.request = chosen
                self.switch_error = None
                self.wake.set()
                if not self.changed.wait_for(lambda: self.request is None, timeout=6):
                    self.request = None
                    raise ValueError("The watcher is busy. Finish the current scan or Globus sign-in and try again.")
                if self.switch_error:
                    raise ValueError(self.switch_error)
            else:
                # After an error, a new selection can recover the watcher. Preserve
                # unfinished work recorded in the previous directory's journal.
                if chosen != previous and previous.is_absolute():
                    previous = previous.resolve()
                    state = auto_transfer.state_for(previous)
                    if auto_transfer.running(state):
                        raise ValueError("Another watcher is using the current folder.")
                    journal = state / "jobs.sqlite3"
                    if journal.exists():
                        with closing(sqlite3.connect(journal.as_uri() + "?mode=ro", uri=True)) as db:
                            self.check_pending(db, previous, config)
                self.persist_selection(chosen, config)
                self.start()
            return dict(message="Watch folder saved. Monitoring will use the selected path.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=0, help="Loopback port; 0 chooses an unused port")
    parser.add_argument("--open", action="store_true", help="Open your private local browser session")
    parser.add_argument("--watch", action="store_true", help="Watch the configured EBL folder while the web UI runs")
    args = parser.parse_args()
    if args.watch:
        runtime = Path(__file__).resolve().parent / "runtime"
        runtime.mkdir(exist_ok=True)
        try:
            with auto_transfer.worker_lock(runtime, "Web Bridge is already open. Use the existing window."):
                serve(args)
        except auto_transfer.WorkerBusy as exc:
            print(str(exc), flush=True)
    else:
        serve(args)


def serve(args):
    server = LocalServer(args.port)
    watcher = None
    url = server.origin + "/#key=" + server.session_key
    print("PCL Web Bridge - local-only", flush=True)
    print("Local: " + url, flush=True)
    print("Keep this URL private. Ctrl+C stops this local session. Submitted Globus tasks continue.", flush=True)
    if args.watch:
        watcher = FolderWatcher(Path(__file__).resolve().parent / "Auto_Transfer" / "config.json")
        server.service.watcher = watcher
        watcher.start()
    if args.open:
        threading.Timer(0.5, webbrowser.open, args=(url,)).start()
    try:
        server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        pass
    finally:
        if watcher is not None:
            watcher.close()
        server.server_close()
        server.service.close()


if __name__ == "__main__":
    main()
