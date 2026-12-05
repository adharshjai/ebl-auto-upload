"""Local web adapter around the existing, unchanged desktop Bridge backends.

No network calls, database startup, file picker, or upload on import/construction.
Only explicit authenticated actions may contact ARC/Globus or write a catalog.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import asdict
from datetime import datetime
import json
import os
from pathlib import Path
import secrets
import sqlite3
import shutil
import subprocess
import sys
import threading
import time

HERE = Path(__file__).resolve().parent
DESKTOP = HERE.parent / "ARC_SSH_Bridge"
sys.path.insert(0, str(DESKTOP))

import desktop
import globus_catalog as catalog
import globus_transfer as transfer
import globus_upload as upload
import sql_catalog as sql
from sqlite_catalog import SQLiteCatalog
import ssh_bridge as ssh
from agent_bridge import PclAgentBridge
from agent_protocol import metadata_evidence, authorize_report
from Auto_Transfer.auto_transfer import state_for


def load(path):
    try:
        return transfer.read_json(path)
    except (OSError, ValueError):
        return {}


def json_safe(value):
    return json.loads(json.dumps(value, default=str, allow_nan=False))


def activity_time(record, fallback):
    # Checking a task rewrites its receipt but does not create a new upload.
    for key in ("submitted_utc", "created_utc"):
        value = record.get(key)
        if isinstance(value, str):
            try:
                timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
                if timestamp.tzinfo is not None:
                    return timestamp.timestamp()
            except (ValueError, OSError, OverflowError):
                pass
    return fallback


def user_error(exc):
    if isinstance(exc, sqlite3.Error):
        return "SQLite operation failed. Check the database setup and SQL syntax; the SQL console is read-only."
    if isinstance(exc, (ValueError, FileNotFoundError)):
        return str(exc)[:3000]
    if isinstance(exc, PermissionError):
        return "Permission denied. Check this computer's file/database permissions."
    if isinstance(exc, (transfer.SubmissionUncertain, catalog.CatalogSubmissionUncertain)):
        return "Submission outcome is uncertain. Do not submit again. Open Activity and check the saved task; retry only the SAME saved Globus submission."
    if type(exc).__module__.startswith("psycopg"):
        return sql.safe_error(exc)
    return transfer.safe_error(exc)


def pick_native(kind):
    """A real OS picker runs separately; the browser never supplies local paths."""
    reply = subprocess.run([sys.executable, str(HERE / "native_picker.py"), kind],
        capture_output=True, text=True, encoding="utf-8", timeout=600,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    if reply.returncode:
        raise RuntimeError("The native file picker failed. Check that PySide6 is installed.")
    return json.loads(reply.stdout).get("path")


class BridgeService:
    def __init__(self, storage=None, old_storage=None, picker=pick_native,
                 globus=None, database=None, terminal_launcher=desktop.launch, agent=None, watcher=None):
        self.root = Path(storage or HERE / "runtime")
        self.old = Path(old_storage or DESKTOP)
        self.picker, self.launch = picker, terminal_launcher
        self.watcher = watcher
        saved = load(self.old / "globus_settings.json")
        if saved.get("platform") != sys.platform:
            saved.pop("source_collection", None)
        manual, search = load(self.old / "manual_settings.json"), load(self.old / "catalog_settings.json")
        self.settings = dict(upload.defaults(), username=manual.get("username", ""),
            ssh_folder=manual.get("parent", ssh.DEFAULT_PARENT),
            index_id=search.get("index_id", ""), group_id=search.get("group_id", ""),
            client_id=saved.get("client_id", transfer.TUTORIAL_CLIENT))
        for key in ("source_collection", "destination_collection", "destination_folder"):
            if key in saved:
                self.settings[key] = saved[key]
        own = load(self.root / "settings.json")
        if own.get("platform") != sys.platform:
            own.pop("source_collection", None)
        self.settings.update({k: own[k] for k in self.settings if k in own})
        self.globus = globus or transfer.GlobusBridge(self.settings["client_id"], self.root / "globus_records")
        self.database = database or SQLiteCatalog()
        self.agent = agent or PclAgentBridge()
        self.agent_state = dict(ready=False, report_ready=False, live_api_verified=False,
            message="PclAgent has not been checked. Globus Search is available separately.")
        self.logged_in = False
        self.search_authorized = False
        self.lock = threading.RLock()
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="pcl-action")
        self.jobs, self.selections, self.previews, self.refs, self.terminals = {}, {}, {}, {}, {}
        self.active_upload = None
        self.watcher_jobs = None
        self.import_history()

    def reference(self, path, kind):
        path = Path(path).resolve()
        with self.lock:
            for ident, ref in self.refs.items():
                if ref["path"] == path:
                    return ident
            ident = secrets.token_hex(12)
            self.refs[ident] = dict(path=path, kind=kind)
            return ident

    def import_history(self):
        for base in (self.old, self.root):
            for pattern, kind in (("records/*/result.json", "ssh"),
                                  ("globus_records/*/record.json", "globus"),
                                  ("catalog_records/*/record.json", "search")):
                paths = sorted(base.glob(pattern), key=lambda p: p.stat().st_mtime, reverse=True)[:30]
                for path in paths:
                    record = load(path)
                    if kind == "globus" and record.get("kind") != "globus-transfer-record":
                        continue
                    if kind == "search" and record.get("kind") != "globus-catalog-registration":
                        continue
                    ident = self.reference(path, kind)
                    # Own unresolved uploads survive browser/server restarts.
                    if base == self.root and self.inflight(kind, record):
                        self.active_upload = ident
        if os.environ.get("LOCALAPPDATA"):
            journals = Path(os.environ["LOCALAPPDATA"]) / "PCL_EBL_Auto_Transfer"
            for journal in journals.glob("*/jobs.sqlite3"):
                self.import_auto_history(journal)

    def import_auto_history(self, journal):
        # The worker owns the journal. Opening it read-only also prevents creating
        # an empty database for an inbox that has not submitted its first job.
        try:
            with closing(sqlite3.connect(journal.as_uri() + "?mode=ro", uri=True, timeout=0.2)) as db:
                settings = dict(db.execute("SELECT name, value FROM settings"))
                inbox = Path(settings["inbox"])
                transport, source, destination, parent = json.loads(settings["route"])
                if (state_for(inbox) != journal.parent or transport != "globus"
                        or destination != upload.ARC_COLLECTION or not parent.startswith("/pcl_photonics/")):
                    return
                db.row_factory = sqlite3.Row
                rows = db.execute("""SELECT id AS job_id, folder, stage, task AS task_id FROM jobs
                    WHERE stage != 'READY' ORDER BY rowid DESC LIMIT 80""").fetchall()
            watcher = dict(path=str(inbox), destination=parent, source=source)
            for row in rows:
                self.auto_receipt(watcher, dict(row), journal.parent)
        except (sqlite3.Error, OSError, ValueError, TypeError, AttributeError, KeyError):
            return

    @staticmethod
    def inflight(kind, record):
        if kind == "globus":
            return record.get("state") in ("SUBMITTING", "SUBMISSION_UNCERTAIN", "SUBMITTED", "ACTIVE", "INACTIVE")
        return kind == "ssh" and record.get("plan", {}).get("action") == "upload" and record.get("status") in ("RUNNING", "TRANSFERRING")

    def ref(self, ident, kind=None):
        with self.lock:
            ref = self.refs.get(ident)
        if not ref or (kind and ref["kind"] != kind):
            raise ValueError("Select a saved task from Activity.")
        return ref

    def refresh_terminals(self):
        with self.lock:
            for ident, terminal in list(self.terminals.items()):
                ref = self.refs[ident]
                record = load(ref["path"])
                if (record and record.get("status") not in ("RUNNING", "TRANSFERRING")) or terminal.exited(record):
                    if not record or record.get("status") in ("RUNNING", "TRANSFERRING"):
                        record.update(status="INTERRUPTED", message="SSH worker exited without a success receipt. Partial remote data may remain. No automatic retry.")
                        transfer.save_json(ref["path"], record)
                    self.terminals.pop(ident)
            if self.active_upload and self.active_upload in self.refs:
                ref = self.refs[self.active_upload]
                if not self.inflight(ref["kind"], load(ref["path"])):
                    # A newly launched terminal may not yet have created its receipt.
                    if self.active_upload not in self.terminals:
                        self.active_upload = None

    def blocking_upload(self):
        """Never forget a second unresolved durable journal after a restart."""
        if self.active_upload:
            return self.active_upload
        with self.lock:
            for ident, ref in self.refs.items():
                if ref["path"].is_relative_to(self.root.resolve()) and self.inflight(ref["kind"], load(ref["path"])):
                    self.active_upload = ident
                    return ident
        return None

    @staticmethod
    def record_globus_url(kind, record):
        """Build a read-only File Manager link from a saved location, never a saved URL.

        A file opens its parent folder. Missing/invalid/non-PCL locations have no
        link; this does not verify remote existence or change file permissions.
        """
        if record.get("location_evidence") == "demo_only" or record.get("transport") == "demo":
            return None
        collection = upload.ARC_COLLECTION
        if kind == "search":
            content = record.get("document", {}).get("ingest_data", {}).get("content", {})
            path, collection = content.get("data_path"), content.get("collection_id")
            data_type = content.get("data_type")
        elif kind == "globus":
            spec = record.get("specification", {})
            path, collection = spec.get("destination_path"), spec.get("destination_collection")
            data_type = "dir" if spec.get("recursive") is True else "file" if spec.get("recursive") is False else None
        elif kind == "ssh":
            plan = record.get("plan", {})
            if plan.get("action") != "upload":
                return None
            path = plan.get("uploaded_path")
            directory = plan.get("local", {}).get("is_directory")
            data_type = "dir" if directory is True else "file" if directory is False else None
        else:
            return None
        if not isinstance(path, str) or not collection:
            return None
        try:
            _, path, collection = sql.locations(path, collection)
            if not path.startswith("/pcl_photonics/"):
                return None
            return catalog.file_manager_url(collection, path, data_type)
        except (ValueError, TypeError):
            return None

    def watcher_state(self):
        if self.watcher is None:
            return dict(state="stopped", path="", destination="", recent=[],
                        interval_seconds=None, quiet_seconds=None,
                        detail="Open Start_Web_Bridge.cmd to enable automatic folder uploads.")
        snapshot = self.watcher.snapshot()
        # Catch bursts of more jobs than fit in the watcher's short Settings list.
        current = (snapshot["path"], tuple((item["job_id"], item.get("stage"))
                   for item in snapshot["recent"] if item.get("job_id")))
        if current != self.watcher_jobs and current[1] and os.environ.get("LOCALAPPDATA"):
            self.import_auto_history(state_for(Path(current[0]).resolve()) / "jobs.sqlite3")
        self.watcher_jobs = current
        recent = []
        for item in snapshot["recent"]:
            row = dict(item)
            if row.get("job_id"):
                receipt = self.auto_receipt(snapshot, row)
                if receipt:
                    row["receipt"] = receipt
            recent.append(row)
        return dict(snapshot, recent=recent)

    def auto_receipt(self, watcher, row, state_dir=None):
        # Resolve the worker's own receipt using its journal. Browser input never
        # supplies the record path, task ID or destination for these actions.
        try:
            job_id = transfer.uuid_text(row["job_id"])
            state_dir = state_dir or state_for(Path(watcher["path"]).resolve())
            path = state_dir / "globus-receipts" / job_id / "record.json"
            record = transfer.GlobusBridge.load_record(path)
            spec = record["specification"]
            parent = watcher["destination"].rstrip("/")
            named_path = parent + "/" + row["folder"]
            stored_path = spec["destination_path"]
            if (not isinstance(record.get("state"), str)
                    or stored_path not in (named_path, parent + "/" + job_id)
                    or spec["destination_collection"] != upload.ARC_COLLECTION
                    or (watcher.get("source") and spec.get("source_collection") != watcher["source"])
                    or spec["recursive"] is not True
                    or Path(spec["source_path"]).name != row["folder"]
                    or (row.get("task_id") and row["task_id"] != record.get("task_id"))):
                return None
            mtime = path.stat().st_mtime
        except (OSError, ValueError, AttributeError, KeyError, TypeError):
            return None
        stage = row.get("stage")
        status = {"FAILED": "FAILED", "REVIEW": "REVIEW", "TRANSFERRED": "SUCCEEDED",
                  "DONE": "SUCCEEDED"}.get(stage, record["state"])
        with self.lock:
            ident = self.reference(path, "auto")
            activity = dict(id=ident, kind="auto", title=stored_path if stored_path == named_path else row["folder"],
                            destination_path=stored_path,
                            folder=row["folder"], job_id=job_id, state=status,
                            task_id=record.get("task_id"), open_url=self.record_globus_url("globus", record),
                            mtime=mtime, activity_time=activity_time(record, mtime),
                            updated=record.get("last_checked_utc", record.get("created_utc", "")))
            self.refs[ident]["activity"] = activity
            return activity

    def snapshot(self):
        self.refresh_terminals()
        watcher = self.watcher_state()
        with self.lock:
            activities = []
            auto_tasks = {r["activity"]["task_id"] for r in self.refs.values()
                          if r["kind"] == "auto" and r["activity"]["task_id"]}
            for ident, ref in self.refs.items():
                if ref["kind"] == "auto":
                    activities.append(ref["activity"])
                    continue
                record = load(ref["path"])
                if ref["kind"] == "globus" and record.get("task_id") in auto_tasks:
                    continue
                plan = record.get("plan", {})
                spec = record.get("specification", {})
                content = record.get("document", {}).get("ingest_data", {}).get("content", {})
                mtime = ref["path"].stat().st_mtime if ref["path"].exists() else 0
                activities.append(dict(id=ident, kind=ref["kind"], state=record.get("state", record.get("status", "WAITING_FOR_TERMINAL")),
                    title=content.get("title") or plan.get("uploaded_path") or plan.get("parent") or spec.get("destination_path") or ref["path"].parent.name,
                    open_url=self.record_globus_url(ref["kind"], record),
                    task_id=record.get("task_id"), updated=record.get("last_checked_utc", record.get("created_utc", "")),
                    mtime=mtime, activity_time=activity_time(record, mtime)))
            activities.sort(key=lambda x: x["activity_time"], reverse=True)
            return json_safe(dict(settings=self.settings, watcher=watcher, platform=sys.platform,
                logged_in=self.logged_in, search_authorized=self.search_authorized,
                sql_location="This computer · SQLite", rag_connected=bool(self.agent_state.get("ready")),
                agent_status=self.agent_state,
                ssh_available=bool(shutil.which("ssh") and shutil.which("scp")),
                active_upload=self.active_upload, activity=activities[:80],
                jobs=[{k: j[k] for k in ("id", "action", "state")} for j in self.jobs.values()]))

    def submit(self, action, args):
        if action not in self.ACTIONS:
            raise ValueError("Unknown action.")
        with self.lock:
            if sum(j["state"] in ("QUEUED", "RUNNING") for j in self.jobs.values()) >= 4:
                raise ValueError("Please wait for the current actions to finish.")
            ident = secrets.token_hex(12)
            # Retain recent job results only, never credentials.
            if len(self.jobs) >= 150:
                for key in list(self.jobs):
                    if self.jobs[key]["state"] not in ("RUNNING", "QUEUED"):
                        self.jobs.pop(key)
                        break
            self.jobs[ident] = dict(id=ident, action=action, state="QUEUED")
        self.executor.submit(self.run, ident, action, args)
        return ident

    def run(self, ident, action, args):
        with self.lock:
            self.jobs[ident]["state"] = "RUNNING"
        try:
            result = self.perform(action, args)
            with self.lock:
                self.jobs[ident].update(state="SUCCEEDED", result=json_safe(result))
        except Exception as exc:
            with self.lock:
                self.jobs[ident].update(state="FAILED", error=user_error(exc))

    def job(self, ident):
        with self.lock:
            if ident not in self.jobs:
                raise ValueError("Unknown action receipt. Refresh the page.")
            return dict(self.jobs[ident])

    def search_service(self):
        return catalog.CatalogService(self.globus.ensure_search_client(), self.globus.ensure_client(), self.root / "catalog_records")

    def persist_settings(self):
        transfer.save_json(self.root / "settings.json", dict(self.settings, platform=sys.platform))

    def launch_ssh(self, plan):
        run = self.root / "records" / ("web_" + secrets.token_hex(12))
        transfer.save_json(run / "plan.json", plan)
        ident = self.reference(run / "result.json", "ssh")
        # Journal before launching, so refresh/restart never invents success.
        transfer.save_json(run / "result.json", dict(status="RUNNING", plan=plan,
            steps=[], content_verified=False, created_utc=transfer.now()))
        try:
            terminal = self.launch(run / "plan.json")
        except Exception:
            transfer.save_json(run / "result.json", dict(status="FAILED", plan=plan,
                message="Native terminal could not be launched; no success was recorded."))
            raise
        with self.lock:
            self.terminals[ident] = terminal
            if plan["action"] == "upload":
                self.active_upload = ident
        return dict(receipt_id=ident, message="Complete password / Duo in the native terminal. Watch Activity for the outcome. Registration is a separate confirmation after success.")

    def document(self, args):
        # Transport/evidence may only be inherited from a validated saved receipt.
        base = {}
        if args.get("receipt_id"):
            base = sql.import_record(self.ref(args["receipt_id"])["path"])
        for key in ("title", "sample_id", "instrument", "acquired_utc", "session_id", "metadata", "is_simulation"):
            if key in args:
                base[key] = args[key]
        path = args.get("arc_path") or args.get("data_path") or base.get("arc_path")
        if base and "arc_path" in base and path:
            if sql.locations(path)[0] != base["arc_path"]:
                raise ValueError("The path changed. Clear the receipt and register it as a manually confirmed location.")
        base["arc_path"] = path
        return sql.validate(base)

    def search_document(self, args):
        doc = self.document(args)
        return catalog.entry_document(self.settings["group_id"], collection_id=doc["collection_id"],
            data_path=doc["globus_path"], title=doc["title"], session_id=doc["session_id"],
            sample_id=doc["sample_id"], instrument=doc["instrument"],
            acquired_utc=str(doc["acquired_utc"] or ""), sha256=args.get("sha256", ""),
            transfer_task_id=doc["transfer_reference"] if doc["transport"] == "globus" else "")

    def perform(self, action, args):
        if action == "choose_watch_folder":
            if args:
                raise ValueError("Use the folder picker to select the folder to watch.")
            if self.watcher is None:
                raise ValueError("Open Start_Web_Bridge.cmd to enable automatic folder uploads.")
            path = self.picker("watch_folder")
            if not path:
                return dict(cancelled=True, message="Folder selection cancelled.")
            return self.watcher.choose(path)
        if action == "history_refresh":
            self.import_history()
            return dict(message="Saved local receipts refreshed. Remote task statuses were not checked automatically.")
        if action == "choose_source":
            kind = args.get("kind")
            if kind not in ("file", "folder"):
                raise ValueError("Choose File or Folder.")
            path = self.picker(kind)
            if not path:
                return dict(cancelled=True)
            info = ssh.inspect_source(path)
            ident = secrets.token_hex(16)
            self.selections[ident] = info
            return dict(selection_id=ident, **info)
        if action == "preview_upload":
            selection = self.selections.get(args.get("selection_id"))
            if not selection:
                raise ValueError("Select a local file/folder using the picker first.")
            route = args.get("route")
            if route == "ssh":
                plan = ssh.make_manual_plan(args.get("username", ""), args.get("parent", ""), selection["source"])
                target, info = plan["uploaded_path"], plan["local"]
                detail = "\n\n".join(ssh.display_command(a) for a in ssh.commands(plan))
                spec = None
            elif route == "globus":
                spec, info = upload.make_spec(selection["source"], self.settings["source_collection"],
                    self.settings["destination_collection"], args.get("parent", ""))
                target, plan, detail = spec.destination_path, None, json.dumps(asdict(spec), indent=2)
            else:
                raise ValueError("Choose SSH or Globus.")
            ticket = secrets.token_hex(16)
            self.previews[ticket] = dict(route=route, plan=plan, spec=spec, info=info, created=time.monotonic())
            return dict(preview_id=ticket, destination=target, info=info, details=detail)
        if action == "upload":
            if args.get("confirmed") is not True:
                raise ValueError("Confirm that acquisition is complete and same-name remote files may be replaced.")
            self.refresh_terminals()
            if self.blocking_upload():
                raise ValueError("An upload is active or unresolved. Check it in Activity before starting another.")
            preview = self.previews.pop(args.get("preview_id"), None)
            if not preview or time.monotonic() - preview["created"] > 600:
                raise ValueError("Upload preview expired or was already used. Review the upload again.")
            if ssh.inspect_source(preview["info"]["source"]) != preview["info"]:
                raise ValueError("The source changed since preview. Wait for acquisition to finish and review again.")
            if preview["route"] == "ssh":
                return self.launch_ssh(preview["plan"])
            try:
                path, record = upload.submit_checked(self.globus, preview["info"]["source"], preview["spec"])
            except transfer.SubmissionUncertain as exc:
                self.active_upload = self.reference(exc.record_path, "globus")
                raise
            ident = self.reference(path, "globus")
            self.active_upload = ident
            return dict(receipt_id=ident, record=record, message="Globus task submitted, not yet complete. Check Activity until SUCCEEDED, then register metadata.")
        if action == "globus_login":
            if args.get("search"):
                self.globus.ensure_search_client()
            result = self.globus.login()
            self.logged_in = bool(result["logged_in"])
            self.search_authorized = self.search_authorized or bool(args.get("search"))
            return result
        if action == "globus_logout":
            result = self.globus.logout()
            self.logged_in = self.search_authorized = False
            return result
        if action == "save_settings":
            updates = {k: args[k] for k in self.settings if k in args and k not in ("platform", "client_id")}
            if "username" in updates and updates["username"]:
                updates["username"] = ssh.user_name(updates["username"])
            if "ssh_folder" in updates:
                updates["ssh_folder"] = ssh.remote_parent(updates["ssh_folder"])
            if "destination_folder" in updates:
                updates["destination_folder"] = transfer.collection_path(updates["destination_folder"])
                if not updates["destination_folder"].startswith("/pcl_photonics/"):
                    raise ValueError("Use a dataset parent under /pcl_photonics/.")
            for key in ("source_collection", "destination_collection", "index_id", "group_id"):
                if updates.get(key):
                    updates[key] = transfer.uuid_text(updates[key])
            if updates.get("destination_collection", upload.ARC_COLLECTION) != upload.ARC_COLLECTION:
                raise ValueError("This Bridge targets the VT ARC Projects collection.")
            # Frozen previews must not survive a change to collection configuration.
            self.previews.clear()
            self.settings.update(updates)
            self.persist_settings()
            return dict(message="Web settings saved. Existing desktop settings and file permissions were not changed.")
        if action == "sql_status":
            return self.database.status()
        if action == "sql_start":
            return self.database.initialize()
        if action == "sql_backup":
            return dict(backup_path=str(self.database.backup()), message="SQLite backup created. It is not an ARC/raw-file backup.")
        if action == "sql_search":
            rows = self.database.search(args.get("query", ""), sample=args.get("sample", ""), instrument=args.get("instrument", ""))
            return dict(rows=[self.with_link(row) for row in rows], limit=100)
        if action == "sql_query":
            return self.database.query(args.get("statement", ""))
        if action in ("sql_register", "search_register", "metadata_preview"):
            doc = self.document(args)
            if action == "metadata_preview":
                return dict(document=json_safe(doc), search_document=self.search_document(args) if self.settings["group_id"] else None)
            if args.get("confirmed") is not True:
                raise ValueError("Confirm that acquisition is complete, the ARC path is correct, and the metadata is approved for this catalog.")
            if action == "sql_register":
                return dict(row=self.with_link(self.database.register(doc)), message="Saved in local SQLite. Raw files were not uploaded or changed. Globus Search was not updated.")
            document = self.search_document(args)
            subject = document["ingest_data"]["subject"]
            for ref in self.refs.values():
                saved = load(ref["path"]) if ref["kind"] == "search" else {}
                if saved.get("document", {}).get("ingest_data", {}).get("subject") == subject and saved.get("state") in ("SUBMITTING", "SUBMISSION_UNCERTAIN", "PENDING", "ACTIVE"):
                    raise ValueError("This subject already has an unresolved Search task. Check Activity before updating it.")
            try:
                path, record = self.search_service().register(self.settings["index_id"], document)
            except catalog.CatalogSubmissionUncertain as exc:
                self.reference(exc.record_path, "search")
                raise
            return dict(receipt_id=self.reference(path, "search"), record=record,
                message="Search registration submitted. Check Activity until INDEXED. Local SQLite was not updated.")
        if action == "receipt_draft":
            ref = self.ref(args.get("id"))
            doc = sql.import_record(ref["path"])
            if ref["kind"] == "auto":
                spec = transfer.GlobusBridge.load_record(ref["path"])["specification"]
                doc.update(title=Path(spec["source_path"]).name, instrument="EBL", session_id=ref["path"].parent.name)
            return dict(document=json_safe(doc), receipt_id=args["id"], message="Draft from a saved successful receipt. This is historical evidence, not a fresh ARC checksum/existence check.")
        if action == "import_metadata":
            path = self.picker("metadata")
            if not path:
                return dict(cancelled=True)
            doc = sql.import_record(path)
            # Do not trust arbitrary uploaded JSON as provenance. A copy is retained.
            out = self.root / "imports" / (secrets.token_hex(12) + ".json")
            transfer.save_json(out, json_safe(doc))
            ident = self.reference(out, "metadata")
            return dict(document=json_safe(doc), receipt_id=ident)
        if action == "latest_receipt":
            wanted = args.get("kind", "ssh")
            refs = [(ident, ref) for ident, ref in self.refs.items() if ref["kind"] == wanted and ref["path"].exists()]
            refs.sort(key=lambda x: x[1]["path"].stat().st_mtime, reverse=True)
            for ident, ref in refs:
                try:
                    return dict(document=json_safe(sql.import_record(ref["path"])), receipt_id=ident)
                except (ValueError, KeyError, OSError):
                    continue
            raise ValueError("No saved successful upload found for that route. Upload first, import a receipt, or enter an existing ARC path.")
        if action == "arc_browse":
            path = transfer.collection_path(args.get("path", "/pcl_photonics"))
            if path != "/pcl_photonics" and not path.startswith("/pcl_photonics/"):
                raise ValueError("Browse within /pcl_photonics only.")
            # Directory browsing requires Transfer scope only, not Search scope.
            svc = catalog.CatalogService.__new__(catalog.CatalogService)
            svc.transfer = self.globus.ensure_client()
            return svc.list_directory(upload.ARC_COLLECTION, path)
        if action == "search_query":
            return self.search_service().query(self.settings["index_id"], args.get("query", ""), offset=int(args.get("offset", 0)))
        if action == "search_indexes":
            return dict(indexes=self.search_service().list_indexes())
        if action == "search_index_check":
            return self.search_service().index_info(self.settings["index_id"])
        if action == "search_index_create":
            if args.get("confirmed") is not True:
                raise ValueError("Confirm creation of a new trial index. Existing indexes are not changed.")
            result = self.search_service().create_test_index(args.get("name", ""))
            self.settings["index_id"] = transfer.uuid_text(result["id"])
            self.persist_settings()
            return result
        if action == "ssh_check":
            if args.get("confirmed") is not True:
                raise ValueError("Confirm the read-only ARC check.")
            return self.launch_ssh(ssh.make_check_plan(args.get("username", self.settings["username"]), sql.locations(args.get("arc_path", ""))[0]))
        if action in ("task_check", "task_events", "task_cancel", "task_retry", "record"):
            ref = self.ref(args.get("id"))
            record = load(ref["path"])
            if action == "record":
                return record
            if ref["kind"] == "auto" and action in ("task_check", "task_events"):
                task_id = record.get("task_id")
                if not task_id:
                    raise ValueError("Globus has not issued a task ID for this transfer yet.")
                # Only the watcher advances its receipt and SQLite registration.
                if action == "task_check":
                    return self.globus.task_status(task_id)
                return self.globus.events(task_id)
            if ref["kind"] == "globus":
                if action == "task_check":
                    if not record.get("task_id"):
                        raise ValueError("No task ID was received. Inspect Globus Activity; use Retry SAME submission only for an uncertain Transfer request.")
                    result = self.globus.task_status(record["task_id"], ref["path"])
                    if self.inflight("globus", load(ref["path"])):
                        self.active_upload = args["id"]
                    return result
                if action == "task_events":
                    return self.globus.events(record["task_id"])
                if args.get("confirmed") is not True:
                    raise ValueError("Explicit confirmation is required for cancel/retry.")
                if action == "task_cancel":
                    return self.globus.cancel(record["task_id"], ref["path"])
                path, result = self.globus.retry_saved(ref["path"])
                self.active_upload = args["id"]
                return result
            if ref["kind"] == "search" and action == "task_check":
                return self.search_service().check_registration(ref["path"])[1]
            if ref["kind"] == "ssh" and action == "task_check":
                self.refresh_terminals()
                return load(ref["path"])
            raise ValueError("This action is not supported for that receipt.")
        if action == "rag_search":
            self.agent.require_configured()
            question = args.get("question", "")
            if not isinstance(question, str) or not 1 <= len(question.strip()) <= 4000 or "\0" in question:
                raise ValueError("Enter an Agent question of 1–4,000 characters.")
            if args.get("confirmed") is not True:
                raise ValueError("Confirm sending your question and authorized evidence to the VT ARC model.")
            self.agent_state = self.agent.probe()
            if not self.agent_state.get("ready"):
                raise ValueError("PclAgent is not ready. Check its isolated dependencies and ARC API key locally; Globus Search remains available.")
            service = self.search_service()
            page = service.query(self.settings["index_id"], args.get("query", ""), offset=0)
            metadata = metadata_evidence(page["rows"])
            reports, warnings = [], []
            if len(page["rows"]) > 12 or page.get("has_next"):
                warnings.append("Metadata evidence is limited to 12 records from the first Search page. Narrow the search terms for a specific comparison.")
            if args.get("include_reports") is True:
                if not self.agent_state.get("report_ready"):
                    raise ValueError("Report RAG is not ready. Configure the worker's catalog and retrieval dependencies first, or use metadata only.")
                for candidate in self.agent.candidates(question)[:6]:
                    try:
                        authorized = authorize_report(service.search, self.settings["index_id"], candidate)
                    except Exception as exc:
                        if getattr(exc, "http_status", None) in (403, 404):
                            authorized = None
                        else:
                            raise ValueError("Could not verify report visibility in Globus Search. No report passages were sent to ARC.") from None
                    if authorized:
                        reports.append(authorized)
                if not reports:
                    warnings.append("None of the retrieved report candidates was authorized in the selected Search index. Only visible metadata can be used; this is not an exhaustive search of all accessible reports.")
            result = self.agent.answer(question, metadata, reports)
            result["warnings"] = warnings
            result["search_index_id"] = self.settings["index_id"]
            return result
        if action == "agent_status":
            try:
                self.agent_state = self.agent.probe()
            except ValueError as exc:
                self.agent_state = dict(ready=False, report_ready=False, live_api_verified=False, message=str(exc))
            return self.agent_state
        raise ValueError("Unknown action.")

    @staticmethod
    def with_link(row):
        row = dict(row)
        if row.get("location_evidence") != "demo_only":
            try:
                _, path, collection = sql.locations(row["arc_path"])
                row["open_url"] = catalog.file_manager_url(collection, path, row.get("metadata", {}).get("data_type"))
            except (ValueError, KeyError):
                pass
        return row

    ACTIONS = frozenset(("history_refresh", "choose_source", "preview_upload", "upload", "globus_login", "globus_logout",
        "save_settings", "choose_watch_folder", "sql_status", "sql_start", "sql_backup", "sql_search", "sql_query", "sql_register",
        "search_register", "metadata_preview", "receipt_draft", "latest_receipt", "import_metadata", "arc_browse",
        "search_query", "search_indexes", "search_index_check", "search_index_create", "ssh_check",
        "task_check", "task_events", "task_cancel", "task_retry", "record", "rag_search", "agent_status"))

    def close(self):
        self.executor.shutdown(wait=False, cancel_futures=True)
        # Do not terminate SSH, Globus tasks or PostgreSQL when closing this UI.
