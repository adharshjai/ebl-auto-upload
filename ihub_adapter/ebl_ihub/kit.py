"""Read-only access to the upload kit: its config, job journal, lock and Globus receipts.

The adapter never writes to the kit's journal and never takes the kit's worker lock.
The only write it can trigger is the kit's own mark_ready(), which creates a
ready marker next to a job folder (the same thing Start_Web_Bridge.cmd mark-ready does).
"""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
import importlib
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import sqlite3
import stat
import sys
import time
import uuid

STAGES = ("READY", "SUBMITTING", "ACTIVE", "TRANSFERRED", "DONE", "FAILED", "REVIEW")
FINISHED = ("DONE", "FAILED", "REVIEW")


class KitProblem(RuntimeError):
    """The kit is not set up in a way the adapter can use. The message is safe to show."""


def load_kit_module(kit_folder):
    """Import the kit's Auto_Transfer.auto_transfer (stdlib only, no Globus import)."""
    web = Path(kit_folder) / "PCL_Web_Bridge_ARC"
    if not (web / "Auto_Transfer" / "auto_transfer.py").is_file():
        raise KitProblem(f"Upload kit not found in {kit_folder}. Set kit_folder in the adapter config.")
    if str(web) not in sys.path:
        sys.path.insert(0, str(web))
    return importlib.import_module("Auto_Transfer.auto_transfer")


@dataclass(frozen=True)
class KitSettings:
    inbox: Path | None
    detection: str
    destination_collection: str
    destination_folder: str
    state: Path | None
    problem: str | None = None


class Kit:
    def __init__(self, kit_folder, kit_config=None, module=None):
        self.folder = Path(kit_folder)
        self.config_file = Path(kit_config) if kit_config else (
            self.folder / "PCL_Web_Bridge_ARC" / "Auto_Transfer" / "config.json")
        self.at = module or load_kit_module(self.folder)

    # ---- config ---------------------------------------------------------------

    def settings(self) -> KitSettings:
        """Re-read the kit config each time: the lab can change the watch folder."""
        try:
            config = json.loads(self.config_file.read_text(encoding="utf-8-sig"))
        except FileNotFoundError:
            return KitSettings(None, "markers", "", "", None,
                               f"Kit config missing: {self.config_file.name}. Run the kit setup first.")
        except (OSError, ValueError) as exc:
            return KitSettings(None, "markers", "", "", None, f"Cannot read the kit config: {exc}")
        detection = config.get("detection", "markers")  # the kit's own default
        collection = str(config.get("destination_collection") or "")
        folder = str(config.get("destination_folder") or "").rstrip("/")
        raw = config.get("inbox") or ""
        if not raw:
            return KitSettings(None, detection, collection, folder, None,
                               "No watch folder set in the kit. Use Start_Web_Bridge.cmd choose-folder.")
        try:
            inbox = self.at.watch_path(raw)
            return KitSettings(inbox, detection, collection, folder, self.at.state_for(inbox))
        except (OSError, ValueError, KeyError) as exc:
            return KitSettings(None, detection, collection, folder, None, f"Watch folder problem: {exc}")

    # ---- journal --------------------------------------------------------------

    def _read(self, state, query, args=(), attempts=4):
        path = Path(state) / "jobs.sqlite3"
        if not path.is_file():
            return []
        last = None
        for attempt in range(attempts):
            try:
                with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1.0)) as db:
                    db.row_factory = sqlite3.Row
                    return [dict(row) for row in db.execute(query, args)]
            except sqlite3.OperationalError as exc:
                # Busy while the kit writes, or the table does not exist yet.
                if "no such table" in str(exc):
                    return []
                last = exc
                time.sleep(0.2 * (attempt + 1))
        raise KitProblem(f"Kit journal busy: {last}")

    def jobs(self, state, limit=None):
        query = "SELECT rowid AS seq, id, folder, manifest, stage, task, record, error FROM jobs ORDER BY rowid"
        rows = self._read(state, query)
        return rows[-limit:] if limit else rows

    def job(self, state, key):
        rows = self._read(state, "SELECT rowid AS seq, id, folder, manifest, stage, task, record, error "
                                 "FROM jobs WHERE id=? OR folder=? ORDER BY rowid DESC", (key, key))
        return rows[0] if rows else None

    def waiting_folders(self, state):
        known = {os.path.normcase(row["folder"]) for row in self._read(state, "SELECT folder FROM jobs")}
        rows = self._read(state, "SELECT name FROM watched_folders WHERE signature IS NOT NULL")
        return [row["name"] for row in rows if row["name"] not in known]

    # ---- watcher lock ---------------------------------------------------------

    @staticmethod
    def watcher_state(state, os_name=None) -> str:
        """running | stopped | unknown, without ever taking the kit's lock.

        On Windows the kit holds an msvcrt byte-range lock on byte 0 of worker.lock.
        Those locks are mandatory, so a plain read of that byte fails while the kit
        runs. Other platforms use advisory flock, which a read cannot see.
        """
        if state is None:
            return "unknown"
        if (os_name or os.name) != "nt":
            return "unknown"
        lock = Path(state) / "worker.lock"
        try:
            with lock.open("rb") as stream:
                stream.read(1)
        except FileNotFoundError:
            return "stopped"
        except PermissionError:
            return "running"
        except OSError as exc:
            # ERROR_LOCK_VIOLATION (33) surfaces as OSError on some Python builds.
            return "running" if getattr(exc, "winerror", None) == 33 else "unknown"
        return "stopped"

    # ---- receipts -------------------------------------------------------------

    @staticmethod
    def receipt(state, job_id):
        """Destination of a submitted transfer, from the kit's Globus receipt."""
        try:
            name = str(uuid.UUID(job_id))
        except (TypeError, ValueError):
            return None
        path = Path(state) / "globus-receipts" / name / "record.json"
        try:
            if path.stat().st_size > 4 * 1024 * 1024:
                return None
            spec = json.loads(path.read_text(encoding="utf-8")).get("specification") or {}
        except (OSError, ValueError, AttributeError):
            return None
        dest, collection = spec.get("destination_path"), spec.get("destination_collection")
        if not isinstance(dest, str) or not isinstance(collection, str):
            return None
        return {"arc_path": dest, "destination_collection": collection}

    # ---- mark ready -----------------------------------------------------------

    def mark_ready(self, folder_name):
        """Run the kit's mark_ready on one direct child of the inbox. Returns (marker, manifest)."""
        settings = self.settings()
        if settings.inbox is None:
            raise KitProblem(settings.problem or "No watch folder set in the kit.")
        if settings.detection != "markers":
            raise KitProblem("The kit is in folders mode, so it uploads folders without a ready signal. "
                             "Set \"detection\": \"markers\" in the kit config and restart the kit to use mark_ready.")
        name = check_folder_name(folder_name)
        inbox = settings.inbox
        path = inbox / name
        try:
            info = self.at.check_entry(path)  # refuses links and junctions
        except FileNotFoundError:
            raise KitProblem(f"No folder named {name} in the watch folder.") from None
        except ValueError as exc:
            raise KitProblem(str(exc)) from None
        if not stat.S_ISDIR(info.st_mode):
            raise KitProblem(f"{name} is not a folder.")
        if path.resolve(strict=True).parent != inbox:
            raise KitProblem(f"{name} is not directly inside the watch folder.")
        try:
            marker = self.at.mark_ready(path)
            return marker, self.at.load_marker(marker)
        except (OSError, ValueError) as exc:
            raise KitProblem(str(exc)) from None


def check_folder_name(value):
    """Accept a single folder name only: no paths, drives, dots or control characters."""
    if not isinstance(value, str):
        raise KitProblem("Give the job folder name as text.")
    name = value.strip()
    if (not name or name in (".", "..") or len(name) > 255
            or any(ch in name for ch in '/\\:*?"<>|') or any(ord(ch) < 32 for ch in name)
            or PurePosixPath(name).name != name or PureWindowsPath(name).name != name
            or name.endswith((" ", "."))):
        raise KitProblem("Give one job folder name from the watch folder, not a path.")
    return name
