"""Upload new, settled EBL folders or exports finalized by a producer marker."""
import argparse
from contextlib import closing, contextmanager
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
import sys
import time
import threading
import uuid


MARKER_SUFFIX = ".ready.json"


class ChangedExport(ValueError):
    """The files no longer match the producer's finalized export."""


def check_entry(path):
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
        raise ValueError(f"Choose an ordinary local file or directory, without links: {path}")
    return info


def entries(source):
    if not stat.S_ISDIR(check_entry(source).st_mode):
        raise ValueError(f"Job directory missing: {source}")
    pending = [source]
    while pending:
        for path in pending.pop().iterdir():
            before = check_entry(path)
            name = path.relative_to(source).as_posix()
            if stat.S_ISDIR(before.st_mode):
                pending.append(path)
            elif not stat.S_ISREG(before.st_mode):
                raise ValueError(f"Unsupported job entry: {path}")
            yield path, name, before


def inventory(source):
    files = {}
    directories = []
    for path, name, before in entries(source):
        if stat.S_ISDIR(before.st_mode):
            directories.append(name)
            continue
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        after = check_entry(path)
        if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            raise ChangedExport(f"File changed while being read: {path}")
        files[name] = [before.st_size, digest.hexdigest()]
    if not files:
        raise ValueError(f"No data files in {source}")
    return {"files": files, "directories": sorted(directories)}


def mark_ready(source):
    source = Path(source).absolute()
    if source.parent == source:
        raise ValueError("Choose one job directory, not a drive.")
    snapshot = inventory(source)
    marker = source.with_name(source.name + MARKER_SUFFIX)
    if marker.exists():
        manifest = load_marker(marker)
        if manifest["inventory"] != snapshot:
            raise ChangedExport("The published job changed. Stage a corrected export in a new job folder.")
        return marker
    manifest = {"format": 1, "job_id": str(uuid.uuid4()), "inventory": snapshot}
    temp = marker.with_name("." + uuid.uuid4().hex + ".tmp")
    try:
        with temp.open("x", encoding="utf-8") as stream:
            json.dump(manifest, stream, ensure_ascii=False, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        # Publish atomically without replacing a marker made by another producer.
        if os.name == "nt":
            os.rename(temp, marker)
        else:
            os.link(temp, marker)
    finally:
        temp.unlink(missing_ok=True)
    return marker


def load_marker(marker):
    if not stat.S_ISREG(check_entry(marker).st_mode):
        raise ValueError(f"Invalid marker: {marker}")
    manifest = json.loads(marker.read_text(encoding="utf-8-sig"))
    if not isinstance(manifest, dict) or manifest.get("format") != 1:
        raise ValueError("Unrecognized ready marker format")
    job = manifest.get("job_id")
    if not isinstance(job, str) or str(uuid.UUID(job)) != job:
        raise ValueError("Invalid ready marker job ID")
    snapshot = manifest.get("inventory")
    if not isinstance(snapshot, dict) or not snapshot.get("files"):
        raise ValueError("Missing ready marker inventory")
    return manifest


class WorkerBusy(RuntimeError):
    pass


@contextmanager
def worker_lock(state, message="Another worker is processing this inbox. Wait for it to finish."):
    # An OS lock is automatically released if the worker is killed.
    with (state / "worker.lock").open("a+b") as stream:
        if stream.tell() == 0:
            stream.write(b".")
            stream.flush()
        stream.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise WorkerBusy(message) from exc
        yield


def running(state):
    if not (state / "worker.lock").exists():
        return False
    try:
        with worker_lock(state):
            return False
    except WorkerBusy:
        return True


def open_journal(state, inbox, identity):
    db = sqlite3.connect(state / "jobs.sqlite3", isolation_level=None)
    try:
        db.row_factory = sqlite3.Row
        db.executescript("""
            CREATE TABLE IF NOT EXISTS settings (name TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS watched_folders (
                name TEXT PRIMARY KEY, signature TEXT, quiet_since REAL, last_seen REAL
            );
            CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY, folder TEXT UNIQUE NOT NULL, manifest TEXT NOT NULL,
                stage TEXT NOT NULL DEFAULT 'READY', token TEXT, task TEXT, record TEXT,
                error TEXT NOT NULL DEFAULT ''
            );
        """)
        for key, value in (("inbox", os.path.normcase(str(inbox))), ("route", identity)):
            db.execute("INSERT OR IGNORE INTO settings VALUES (?,?)", (key, value))
            if db.execute("SELECT value FROM settings WHERE name=?", (key,)).fetchone()[0] != value:
                raise ValueError("This inbox already has a different saved transfer route. Use its original configuration.")
        return db
    except BaseException:
        db.close()
        raise


def discover(db, inbox):
    errors = 0
    for marker in sorted(inbox.glob("*" + MARKER_SUFFIX)):
        try:
            name = marker.name[:-len(MARKER_SUFFIX)]
            if name in ("", ".", ".."):
                raise ValueError("Invalid job directory name")
            manifest = load_marker(marker)
            encoded = json.dumps(manifest, sort_keys=True, ensure_ascii=False)
            job = manifest["job_id"]
            previous = db.execute("SELECT * FROM jobs WHERE id=? OR folder=?", (job, name)).fetchall()
            if previous:
                if len(previous) != 1 or previous[0]["folder"] != name or previous[0]["manifest"] != encoded:
                    raise ValueError("Conflicting job ID, folder, or manifest. Use the original ready marker.")
            else:
                db.execute("INSERT INTO jobs(id, folder, manifest) VALUES (?,?,?)", (job, name, encoded))
        except (OSError, ValueError, TypeError) as exc:
            print(f"Marker {marker.name}: {exc}", file=sys.stderr)
            errors += 1
    return errors


def child_folders(inbox):
    for path in inbox.iterdir():
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISDIR(info.st_mode) and not (getattr(info, "st_file_attributes", 0) & 0x400):
            yield path


def folder_signature(source):
    # Metadata on every nested file detects changes without hashing data on every poll.
    tree = []
    has_files = False
    for _, name, info in entries(source):
        directory = stat.S_ISDIR(info.st_mode)
        if not directory:
            has_files = True
        tree.append((name, directory, info.st_size, info.st_mtime_ns))
    if not has_files:
        return ""
    return hashlib.sha256(json.dumps(sorted(tree)).encode("ascii")).hexdigest()


def baseline(db, inbox):
    if db.execute("SELECT 1 FROM settings WHERE name='folder_baseline'").fetchone():
        return
    db.execute("BEGIN IMMEDIATE")
    try:
        names = [(os.path.normcase(path.name),) for path in child_folders(inbox)]
        db.executemany("INSERT INTO watched_folders(name) VALUES (?)", names)
        db.execute("INSERT INTO settings VALUES ('folder_baseline', '1')")
        db.commit()
    except BaseException:
        db.rollback()
        raise
    print(f"Baseline saved: skipping {len(names)} existing folder(s).", flush=True)


def discover_folders(db, inbox, quiet_seconds, interval):
    baseline(db, inbox)
    recorded = {os.path.normcase(row[0]) for row in db.execute("SELECT folder FROM jobs")}
    states = {row["name"]: row for row in db.execute("SELECT * FROM watched_folders")}
    errors = 0
    present = set()
    for path in child_folders(inbox):
        key = os.path.normcase(path.name)
        present.add(key)
        previous = states.get(key)
        if key in recorded or (previous is not None and previous["signature"] is None):
            continue
        try:
            signature = folder_signature(path)
            now = time.time()
            if (previous is None or signature != previous["signature"]
                    or not 0 <= now - previous["last_seen"] <= max(3 * interval, quiet_seconds)):
                db.execute("INSERT OR REPLACE INTO watched_folders VALUES (?,?,?,?)",
                           (key, signature, now, now))
                if previous is None:
                    print(f"New folder: {path.name} | waiting for files to settle", flush=True)
                continue
            db.execute("UPDATE watched_folders SET last_seen=? WHERE name=?", (now, key))
            if not signature or now - previous["quiet_since"] < quiet_seconds:
                continue
            snapshot = inventory(path)
            if signature != folder_signature(path):
                raise ChangedExport("Contents changed during the final scan.")
            job = str(uuid.uuid4())
            manifest = {"format": 1, "origin": "watch", "job_id": job, "inventory": snapshot}
            db.execute("INSERT INTO jobs(id,folder,manifest) VALUES (?,?,?)",
                       (job, path.name, json.dumps(manifest, ensure_ascii=False, sort_keys=True)))
            print(f"Ready: {path.name} | {len(snapshot['files'])} file(s)", flush=True)
        except (OSError, ValueError) as exc:
            db.execute("UPDATE watched_folders SET signature='' WHERE name=?", (key,))
            print(f"Waiting for {path.name}: {exc}", file=sys.stderr)
            errors += 1
    for key in states.keys() - present - recorded:
        if states[key]["signature"] is not None:
            db.execute("DELETE FROM watched_folders WHERE name=?", (key,))
    return errors


def verify(source, snapshot):
    if inventory(source) != snapshot:
        raise ChangedExport(f"Contents differ from ready marker: {source.name}. Inspect this export.")


def advance(db, row, inbox, backend):
    job, stage = row["id"], row["stage"]
    source = inbox / row["folder"]
    manifest = json.loads(row["manifest"])
    snapshot = manifest["inventory"]
    token, task = row["token"], row["task"]
    if stage in ("READY", "SUBMITTING"):
        marker = source.with_name(source.name + MARKER_SUFFIX)
        if manifest.get("origin") != "watch" and load_marker(marker) != manifest:
            raise ChangedExport(f"Ready marker was changed: {marker.name}. Inspect the saved job before retrying.")
        try:
            verify(source, snapshot)
        except (OSError, ValueError):
            if stage == "READY" and manifest.get("origin") == "watch":
                # No submission token yet. Observe this folder again from scratch.
                db.execute("UPDATE watched_folders SET signature='' WHERE name=?",
                           (os.path.normcase(source.name),))
                db.execute("DELETE FROM jobs WHERE id=?", (job,))
                print(f"Waiting again: {source.name} changed or is busy.", flush=True)
                return 0
            raise
        if stage == "READY":
            backend.preflight(source, job)
            token = backend.new_token()
            # Durable before the first POST. An ambiguous response reuses this token.
            db.execute("UPDATE jobs SET stage='SUBMITTING', token=?, error='' WHERE id=?", (token, job))
        task = backend.submit(source, job, token)
        db.execute("UPDATE jobs SET stage='ACTIVE', task=?, error='' WHERE id=?", (task, job))
        print(f"Submitted {source.name} | {job} | task {task}", flush=True)
        stage = "ACTIVE"
    if stage == "ACTIVE":
        status = backend.status(task)
        if status in ("FAILED", "CANCELED", "CANCELLED"):
            db.execute("UPDATE jobs SET stage='FAILED', error=? WHERE id=?", (str(status), job))
            print(f"Transfer {status}: {source.name} | task {task}", file=sys.stderr)
            return 1
        if status != "SUCCEEDED":
            return 0
        db.execute("UPDATE jobs SET stage='TRANSFERRED', error='' WHERE id=?", (job,))
        stage = "TRANSFERRED"
    if stage == "TRANSFERRED":
        verify(source, snapshot)
        record = backend.register(source, job, task)
        db.execute("UPDATE jobs SET stage='DONE', record=?, error='' WHERE id=?", (record, job))
        print(f"Archived {source.name} | {job} | catalog {record}", flush=True)
    return 0


def process_once(inbox, state_root, backend):
    inbox = Path(inbox).resolve(strict=True)
    state = Path(state_root).resolve()
    if not inbox.is_dir() or inbox.parent == inbox or state.is_relative_to(inbox):
        raise ValueError("Use a dedicated job inbox and keep worker state outside it.")
    state.mkdir(parents=True, exist_ok=True)
    with worker_lock(state), closing(open_journal(state, inbox, backend.identity)) as db:
        return process_jobs(db, inbox, backend, discover(db, inbox))


def process_jobs(db, inbox, backend, errors):
    rows = db.execute("SELECT * FROM jobs WHERE stage NOT IN ('DONE','FAILED','REVIEW') ORDER BY rowid").fetchall()
    for row in rows:
        try:
            errors += advance(db, row, inbox, backend)
        except ChangedExport as exc:
            db.execute("UPDATE jobs SET stage='REVIEW', error=? WHERE id=?", (str(exc), row["id"]))
            print(f"Needs review: {exc}", file=sys.stderr)
            errors += 1
        except Exception as exc:
            # Later passes resume the saved stage rather than creating a new task.
            db.execute("UPDATE jobs SET error=? WHERE id=?", (str(exc), row["id"]))
            print(f"{row['folder']} | {row['id']}: {exc}", file=sys.stderr)
            errors += 1
    return errors


def watch_path(value):
    chosen = Path(value)
    if not chosen.is_absolute() or chosen.parent == chosen or not chosen.is_dir():
        raise ValueError("Choose an existing local data folder below the drive root.")
    check_entry(chosen)
    chosen = chosen.resolve(strict=True)
    if state_for(chosen).resolve().is_relative_to(chosen):
        raise ValueError("Keep worker state outside the watched directory.")
    return chosen


def state_for(inbox):
    key = hashlib.sha256(os.path.normcase(str(inbox)).encode("utf-8")).hexdigest()[:24]
    return Path(os.environ["LOCALAPPDATA"]) / "PCL_EBL_Auto_Transfer" / key


def save_watch_path(file, config, inbox):
    temporary = file.with_name(f".{uuid.uuid4().hex}.tmp")
    try:
        temporary.write_text(json.dumps(dict(config, inbox=str(inbox)), indent=2) + "\n", encoding="utf-8")
        temporary.replace(file)
    finally:
        temporary.unlink(missing_ok=True)


def recent_jobs(db):
    # Folder keys use the same Windows name normalization as discovery. A settled
    # folder lives in both tables after submission; show its actual job only once.
    db.create_function("folder_key", 1, os.path.normcase)
    waiting = db.execute("""SELECT name AS folder, 'WAITING' AS stage, '' AS error
        FROM watched_folders WHERE signature IS NOT NULL
          AND name NOT IN (SELECT folder_key(folder) FROM jobs)
        ORDER BY last_seen DESC LIMIT 5""").fetchall()
    jobs = db.execute("""SELECT folder, stage, id AS job_id, task AS task_id,
            substr(error,1,500) AS error FROM jobs
        ORDER BY (stage NOT IN ('DONE','FAILED','REVIEW')) DESC, rowid DESC LIMIT 5""").fetchall()
    recent = [dict(row) for row in [*waiting, *jobs]]
    for job in recent:
        # Journals from older versions may contain raw SDK exception output.
        text = job["error"].lower()
        if text:
            if "path not allowed" in text or "endpointpermissiondenied" in text:
                job["error"] = "Globus denied access to the path. Check collection access."
            elif "401" in text or "authorization" in text:
                job["error"] = "Globus authorization requires attention."
            else:
                job["error"] = "Check the error in the local Bridge window or CLI status."
    return recent


def main(argv=None, stop_event=None, controller=None):
    if stop_event is None:
        stop_event = threading.Event()
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("mark-ready", help="Publish only after the complete export has arrived.").add_argument("folder", type=Path)
    for action in ("watch", "once", "status", "choose-folder", "stop"):
        sub.add_parser(action).add_argument("--config", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.action == "mark-ready":
        print(mark_ready(args.folder))
        return 0
    config = json.loads(args.config.read_text(encoding="utf-8-sig"))
    if args.action == "choose-folder":
        from tkinter import Tk, filedialog
        root = Tk()
        root.withdraw()
        try:
            selected = filedialog.askdirectory(parent=root, title="Select folder to watch",
                                                initialdir=config["inbox"] or None, mustexist=True)
        finally:
            root.destroy()
        if not selected:
            return 0
        chosen = watch_path(selected)
        save_watch_path(args.config, config, chosen)
        print(f"Watch path saved: {chosen}. Restart the watcher to use it.")
        return 0
    inbox = watch_path(config["inbox"])
    state = state_for(inbox)
    stop_request = state / "stop.request"
    if args.action == "stop":
        if running(state):
            stop_request.touch()
            print("Stop requested. The worker will exit after the current scan or sign-in.")
        else:
            print("The watcher is already stopped.")
        return 0
    if args.action == "status":
        print("Watcher running." if running(state) else "Watcher stopped.")
        if not (state / "jobs.sqlite3").exists():
            print("No worker history for this inbox.")
            return 0
        with closing(sqlite3.connect((state / "jobs.sqlite3").as_uri() + "?mode=ro", uri=True)) as db:
            print(f"Watch path: {inbox}")
            if db.execute("SELECT 1 FROM settings WHERE name='folder_baseline'").fetchone():
                skipped = db.execute("SELECT count(*) FROM watched_folders WHERE signature IS NULL").fetchone()[0]
                print(f"Existing folders skipped: {skipped}")
                known = {os.path.normcase(row[0]) for row in db.execute("SELECT folder FROM jobs")}
                for (name,) in db.execute("SELECT name FROM watched_folders WHERE signature IS NOT NULL"):
                    if name not in known:
                        print(f"{name} | WAITING")
            for row in db.execute("SELECT folder,stage,id,task,record,error FROM jobs ORDER BY rowid"):
                print(" | ".join(str(value or "") for value in row))
        return 0
    interval = config.get("interval_seconds", 15)
    if not isinstance(interval, int) or not 1 <= interval <= 3600:
        raise ValueError("interval_seconds must be from 1 to 3600.")
    mode = config.get("detection", "markers")
    if mode not in ("folders", "markers"):
        raise ValueError("detection must be folders or markers.")
    quiet = config.get("quiet_seconds", 120)
    if mode == "folders" and (type(quiet) is not int or quiet < interval):
        raise ValueError("quiet_seconds must be an integer at least as long as interval_seconds.")
    if state.resolve().is_relative_to(inbox):
        raise ValueError("Keep worker state outside the watched directory.")
    if __package__:
        from .live_globus import LiveBackend
    else:
        from live_globus import LiveBackend
    backend = LiveBackend(config, state)
    try:
        state.mkdir(parents=True, exist_ok=True)
        with worker_lock(state), closing(open_journal(state, inbox, backend.identity)) as db:
            stop_request.unlink(missing_ok=True)
            print(f"Watching {inbox} -> {backend.parent}/ | {mode} | Ctrl+C to stop", flush=True)
            if mode == "folders":
                baseline(db, inbox)
                print(f"Scan every {interval}s; wait for {quiet}s without changes.", flush=True)
            baseline_count = db.execute("SELECT count(*) FROM watched_folders WHERE signature IS NULL").fetchone()[0]
            if controller:
                controller.report("Scanning for new folders." if mode == "folders" else "Waiting for ready markers.",
                                  db, baseline_count)
            signed_in = False
            while not stop_event.is_set() and not stop_request.exists():
                if controller and controller.apply_requested_change(db, inbox, config):
                    return 0
                if mode == "folders":
                    try:
                        errors = discover_folders(db, inbox, quiet, interval)
                    except OSError as exc:
                        print(f"Cannot scan {inbox}: {exc}", file=sys.stderr)
                        if controller:
                            controller.report(f"Cannot scan this folder: {exc}", db, baseline_count)
                        if args.action == "once":
                            return 1
                        (controller or stop_event).wait(interval)
                        continue
                else:
                    errors = discover(db, inbox)
                if stop_event.is_set():
                    break
                pending = db.execute("SELECT 1 FROM jobs WHERE stage NOT IN ('DONE','FAILED','REVIEW') LIMIT 1").fetchone()
                if pending and not signed_in:
                    print("Globus sign-in required for this worker. Follow the browser prompt.", flush=True)
                    if controller:
                        controller.report("Complete the Globus sign-in in your browser.", db, baseline_count)
                    backend.login()
                    signed_in = True
                if stop_event.is_set():
                    break
                errors = process_jobs(db, inbox, backend, errors)
                if controller:
                    detail = ("Check the folder or task details in the Bridge window." if errors else
                              "Monitoring for new folders." if mode == "folders" else "Waiting for ready markers.")
                    controller.report(detail, db, baseline_count)
                if args.action == "once":
                    return int(bool(errors))
                (controller or stop_event).wait(interval)
            print("Watcher stopped. Saved tasks can resume on the next run.", flush=True)
    finally:
        backend.close()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("Worker stopped. Saved tasks resume on the next run.")
    except Exception as error:
        print(f"Error: {error}", file=sys.stderr)
        sys.exit(1)
