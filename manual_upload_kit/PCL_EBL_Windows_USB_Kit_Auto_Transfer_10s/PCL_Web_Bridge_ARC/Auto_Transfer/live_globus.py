"""Globus transfer and catalog adapter for the USB kit's EBL auto uploader."""
from __future__ import annotations

from contextlib import closing
from dataclasses import asdict, replace
import json
from pathlib import Path
import sys


WEB = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(WEB.parent / "ARC_SSH_Bridge"), str(WEB)]

import globus_transfer as transfer
import globus_upload as upload
import sql_catalog
from sqlite_catalog import SQLiteCatalog


class LiveBackend:
    """Constructing this object does not log in, transfer data, or write to disk."""

    def __init__(self, config, state_root):
        self.source = transfer.uuid_text(config["source_collection"])
        self.destination = transfer.uuid_text(config["destination_collection"])
        self.parent = transfer.collection_path(config["destination_folder"]).rstrip("/")
        if self.destination != upload.ARC_COLLECTION:
            raise ValueError("This kit targets the VT ARC Projects collection.")
        if (not self.parent.startswith("/pcl_photonics/") or
                any(part in ("", ".", "..") for part in self.parent[1:].split("/"))):
            raise ValueError("Select an existing destination folder inside /pcl_photonics/.")
        self.identity = json.dumps(["globus", self.source, self.destination, self.parent])
        self.receipts = Path(state_root) / "globus-receipts"
        self.bridge = transfer.GlobusBridge(
            client_id=config.get("client_id", transfer.TUTORIAL_CLIENT), record_root=self.receipts)
        self.catalog = SQLiteCatalog()

    def login(self):
        return self.bridge.login()

    def close(self):
        self.bridge.close()

    def _receipt(self, job_id):
        return self.receipts / transfer.uuid_text(job_id) / "record.json"

    def _spec(self, source, job_id):
        spec, _ = upload.make_spec(source, self.source, self.destination, self.parent)
        if not spec.recursive:
            raise ValueError("An EBL job must be a folder.")
        return replace(spec, label=f"EBL {job_id} {Path(source).name}"[:128]).validated()

    def preflight(self, source, job_id):
        spec = self._spec(source, job_id)
        upload.verify_source(self.bridge, source, spec)
        # Ensure the collection parent exists and is readable. mkdir below reserves
        # the exact child atomically, including when two jobs share a folder name.
        self.bridge.ensure_client().operation_ls(self.destination, path=self.parent, limit=1)

    def new_token(self):
        return transfer.uuid_text(self.bridge.ensure_client().get_submission_id()["value"])

    def submit(self, source, job_id, token):
        token = transfer.uuid_text(token)
        path = self._receipt(job_id)
        spec = self._spec(source, job_id)
        if path.exists():
            record = self.bridge.load_record(path)
            # A retry must use the original destination and submission ID, even
            # when it resumes a receipt created under the old UUID naming scheme.
            legacy_path = self.parent + "/" + transfer.uuid_text(job_id)
            if record["specification"]["destination_path"] == legacy_path:
                spec = replace(spec, destination_path=legacy_path)
            if record["submission_id"] != token or record["specification"] != asdict(spec):
                raise ValueError("The saved Globus receipt belongs to another transfer.")
            if record.get("task_id"):
                return transfer.uuid_text(record["task_id"])
        else:
            record = dict(kind="globus-transfer-record", state="SUBMITTING",
                          created_utc=transfer.now(), submission_id=token, task_id=None,
                          specification=asdict(spec),
                          payload=transfer.plain_payload(transfer.transfer_data(spec, token)))
            # Globus mkdir fails if a file/directory already occupies this path.
            # If interrupted between mkdir and saving the receipt, fail closed on
            # the next mkdir; an empty destination can then be reviewed manually.
            self.bridge.ensure_client().operation_mkdir(self.destination, path=spec.destination_path)
            transfer.save_json(path, record)
        _, record = self.bridge.retry_saved(path)
        return transfer.uuid_text(record["task_id"])

    def status(self, task_id):
        return self.bridge.task_status(task_id)["status"]

    def register(self, source, job_id, task_id):
        path = self._receipt(job_id)
        task_id = transfer.uuid_text(task_id)
        record = self.bridge.load_record(path)
        spec = record["specification"]
        destinations = (self.parent + "/" + Path(source).name, self.parent + "/" + transfer.uuid_text(job_id))
        if (record.get("task_id") != task_id or spec["destination_path"] not in destinations
                or spec["destination_collection"] != self.destination or spec["recursive"] is not True
                or spec["source_collection"] != self.source or spec["source_path"] != upload.source_mapping(source)):
            raise ValueError("The transfer receipt does not match the requested archive.")
        if record["state"] != "SUCCEEDED":
            self.bridge.task_status(task_id, path)
        # The original Bridge validates this receipt and derives the exact ARC
        # filesystem path, collection-relative path, task reference and dataset ID.
        doc = sql_catalog.import_record(path)
        doc.update(title=Path(source).name, session_id=job_id, instrument="EBL")
        self.catalog.initialize()
        return self._register_once(doc)

    def _register_once(self, document):
        # The interactive register() creates an edit revision on each invocation.
        # A crashed worker replaying a successful registration must not edit that
        # row (or overwrite any later metadata changes by a lab member).
        row = sql_catalog.validate(document)
        row["metadata"] = json.dumps(row["metadata"], ensure_ascii=False, allow_nan=False)
        now = transfer.now()
        with closing(self.catalog.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            current = db.execute(
                "SELECT dataset_id, transfer_reference FROM datasets WHERE arc_path=?",
                (row["arc_path"],)).fetchone()
            if current:
                if current["transfer_reference"] != row["transfer_reference"]:
                    raise ValueError("This ARC path is already registered to a different transfer.")
                return current["dataset_id"]
            fields = list(row)
            values = [row[name] for name in fields] + [now, now]
            db.execute(
                f"INSERT INTO datasets ({','.join(fields)},created_utc,updated_utc) "
                f"VALUES ({','.join('?' for _ in values)})", values)
            saved = self.catalog.row(db.execute(
                "SELECT * FROM datasets WHERE dataset_id=?", (row["dataset_id"],)).fetchone())
            db.execute("INSERT INTO revisions(dataset_id,revision,saved_utc,snapshot) "
                       "VALUES(?,?,?,?)", (saved["dataset_id"], saved["revision"], now,
                                            json.dumps(saved, ensure_ascii=False)))
        return row["dataset_id"]
