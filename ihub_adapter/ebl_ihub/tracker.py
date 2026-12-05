"""Turn kit journal stage changes into iHub events, without repeats across restarts."""
from __future__ import annotations

import json
import os
from pathlib import Path
from urllib.parse import quote
import uuid

from .kit import Kit

# Stage the adapter sees -> event it sends. SUBMITTING and TRANSFERRED are short
# internal steps, so they send nothing.
EVENT_FOR_STAGE = {
    "READY": "job_ready",
    "ACTIVE": "transfer_started",
    "DONE": "job_archived",
    "FAILED": "job_failed",
    "REVIEW": "needs_review",
}


def clean_error(stage, text):
    """Short, safe error text, in the spirit of the kit's recent_jobs()."""
    text = (text or "").strip()
    if not text:
        return None
    low = text.lower()
    if "path not allowed" in low or "endpointpermissiondenied" in low:
        return "Globus denied access to the path. Check collection access."
    if "401" in low or "authorization" in low or "sign-in" in low:
        return "Globus authorization requires attention."
    if stage == "FAILED" and text.upper() in ("FAILED", "CANCELED", "CANCELLED"):
        return f"Globus transfer {text.upper()}."
    if stage == "REVIEW":
        return "Files changed after the job was marked ready. Inspect the folder and stage a corrected copy in a new folder."
    return "Check the error in the local Bridge window or CLI status."


def globus_link(collection, path):
    if not collection or not path:
        return None
    return ("https://app.globus.org/file-manager?origin_id=" + quote(collection, safe="")
            + "&origin_path=" + quote(path.rstrip("/") + "/", safe="/"))


def job_reference(row, state):
    """Everything iHub needs to find a job. References only, never file contents."""
    receipt = Kit.receipt(state, row["id"]) or {}
    return {
        "job_id": row["id"],
        "folder": row["folder"],
        "stage": row["stage"],
        "globus_task": row.get("task") or None,
        "dataset_id": row.get("record") or None,
        "arc_path": receipt.get("arc_path"),
        "destination_collection": receipt.get("destination_collection"),
        "globus_link": globus_link(receipt.get("destination_collection"), receipt.get("arc_path")),
        "error": clean_error(row["stage"], row.get("error")),
    }


class StageTracker:
    """Remembers the last stage seen per job in the adapter's own state folder.

    The first run for an inbox records what is already there as a silent baseline,
    so starting the adapter on a busy laptop does not replay old jobs.
    """

    def __init__(self, state_root):
        self.root = Path(state_root)

    def _file(self, kit_state):
        # One file per kit inbox, keyed like the kit's own state folder.
        return self.root / (Path(kit_state).name + ".seen.json")

    def _load(self, path):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data["stages"] if isinstance(data.get("stages"), dict) else None
        except (OSError, ValueError, KeyError, AttributeError):
            return None

    def _save(self, path, stages):
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_name(f".{uuid.uuid4().hex}.tmp")
        try:
            temp.write_text(json.dumps({"format": 1, "stages": stages}, sort_keys=True), encoding="utf-8")
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)

    def changes(self, rows, kit_state):
        """Return [(event_name, row)] for new stages, plus a commit() to call once they are sent."""
        path = self._file(kit_state)
        previous = self._load(path)
        current = {row["id"]: row["stage"] for row in rows}
        if previous is None:
            return [], lambda: self._save(path, current)
        events = []
        for row in rows:
            if previous.get(row["id"]) != row["stage"] and row["stage"] in EVENT_FOR_STAGE:
                events.append((EVENT_FOR_STAGE[row["stage"]], row))
        return events, lambda: self._save(path, current)

