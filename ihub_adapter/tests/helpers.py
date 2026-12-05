"""A fake laptop: temp LOCALAPPDATA, a watch folder, the real kit module and its journal."""
from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import tempfile
import uuid

ADAPTER = Path(__file__).resolve().parents[1]
REPO = ADAPTER.parent
KIT = REPO / "manual_upload_kit" / "PCL_EBL_Windows_USB_Kit_Auto_Transfer_10s"
EXAMPLE = REPO / "example_data" / "70nA_32SQ_design_20250205"
ARC = "8e804f3a-5bac-4b6d-9836-bcd5b9c133ec"


class Laptop:
    def __init__(self, detection="markers"):
        self.tmp = Path(tempfile.mkdtemp(prefix="ebl-ihub-test-"))
        self._old_appdata = os.environ.get("LOCALAPPDATA")
        os.environ["LOCALAPPDATA"] = str(self.tmp / "AppData")
        self.inbox = (self.tmp / "inbox").resolve()
        self.inbox.mkdir()
        self.kit_config = self.tmp / "kit_config.json"
        self.write_kit_config(detection=detection)

        from ebl_ihub.kit import Kit
        self.kit = Kit(KIT, self.kit_config)
        self.at = self.kit.at
        self.state = self.at.state_for(self.inbox)
        self.state.mkdir(parents=True)
        self.identity = json.dumps(["globus", "src", ARC, "/pcl_photonics/ebl"])
        self.adapter_state = self.tmp / "adapter_state"

    def write_kit_config(self, **changes):
        config = {"inbox": str(self.inbox), "source_collection": "", "destination_collection": ARC,
                  "destination_folder": "/pcl_photonics/ebl", "interval_seconds": 5, "detection": "markers"}
        config.update(changes)
        self.kit_config.write_text(json.dumps(config), encoding="utf-8")

    def close(self):
        if self._old_appdata is None:
            os.environ.pop("LOCALAPPDATA", None)
        else:
            os.environ["LOCALAPPDATA"] = self._old_appdata
        shutil.rmtree(self.tmp, ignore_errors=True)

    def journal(self):
        return self.at.open_journal(self.state, self.inbox, self.identity)

    def add_example_job(self, name="70nA_32SQ_design_20250205"):
        shutil.copytree(EXAMPLE, self.inbox / name)
        return name

    def publish(self, name):
        """What the kit does in markers mode: mark-ready, then discover()."""
        marker = self.at.mark_ready(self.inbox / name)
        with closing(self.journal()) as db:
            self.at.discover(db, self.inbox)
        return self.at.load_marker(marker)["job_id"]

    def set_stage(self, job_id, stage, task=None, record=None, error=""):
        with closing(self.journal()) as db:
            db.execute("UPDATE jobs SET stage=?, task=coalesce(?,task), record=coalesce(?,record), error=? WHERE id=?",
                       (stage, task, record, error, job_id))

    def write_receipt(self, job_id, folder):
        path = self.state / "globus-receipts" / job_id / "record.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"kind": "globus-transfer-record", "specification": {
            "destination_path": f"/pcl_photonics/ebl/{folder}", "destination_collection": ARC}}))


def new_uuid():
    return str(uuid.uuid4())
