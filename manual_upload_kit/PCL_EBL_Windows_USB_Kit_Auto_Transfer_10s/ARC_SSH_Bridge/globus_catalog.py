"""Small scientific catalog backed by Globus Search, not a database daemon on ARC.

Import/construction are offline. Cloud writes require an explicit caller action.
Raw data and file permissions are never changed by this module.
"""
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
import re
from urllib.parse import urlencode
import uuid

from globus_transfer import collection_path, now, read_json, safe_error, save_json, uuid_text
from globus_upload import ARC_COLLECTION


def dataset_path(collection, path):
    collection = uuid_text(collection)
    path = PurePosixPath(collection_path(path)).as_posix()
    if path == "/" or path.startswith("/~/"):
        raise ValueError("Use the dataset's absolute collection path, not a root or /~/ path.")
    if collection == ARC_COLLECTION and (path == "/projects" or path.startswith("/projects/")):
        raise ValueError("ARC Globus paths start /pcl_photonics/..., not /projects/....")
    return collection, path


def file_manager_url(collection, path, data_type=None):
    collection, path = dataset_path(collection, path)
    if data_type == "file":
        path = str(PurePosixPath(path).parent)
    return "https://app.globus.org/file-manager?" + urlencode(
        {"origin_id": collection, "origin_path": path})


def text(value, name, required=False, limit=512):
    value = str(value or "").strip()
    if (required and not value) or len(value) > limit or any(ord(ch) < 32 for ch in value):
        raise ValueError(f"Enter a valid {name} (maximum {limit} characters).")
    return value


def session_from_path(path):
    """Use the dataset's name as its catalog ID; do not invent an acquisition date."""
    name = PurePosixPath(collection_path(path)).name
    for suffix in (".tar.gz", ".tar.bz2", ".tar.xz", ".zip", ".tgz"):
        if name.lower().endswith(suffix):
            return name[:-len(suffix)] or name
    return name


def entry_document(group_id, *, collection_id, data_path, title, session_id,
                   instrument="", sample_id="", acquired_utc="", sha256="", transfer_task_id=""):
    """One stable subject per collection/path; repeat registration updates it.

    Dates/hashes are never guessed from names, mtimes, or Transfer verification.
    A manually supplied SHA-256 is explicitly NOT an independently verified hash.
    """
    group_id = uuid_text(group_id)
    collection_id, data_path = dataset_path(collection_id, data_path)
    content = dict(schema="pcl-catalog-v1", project="pcl_photonics",
                   title=text(title, "title", True), session_id=text(session_id, "session ID", True),
                   collection_id=collection_id, data_path=data_path, catalogued_utc=now())
    instrument = text(instrument, "instrument")
    if instrument:
        content["instrument"] = instrument
    sample = text(sample_id, "sample ID")
    if sample:
        content["sample_id"] = sample
    if acquired_utc.strip():
        stamp = datetime.fromisoformat(acquired_utc.strip().replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            raise ValueError("Acquisition time needs a timezone, e.g. 2026-11-16T18:34:00-05:00.")
        content["acquired_utc"] = stamp.astimezone(timezone.utc).isoformat()
    if sha256.strip():
        if not re.fullmatch(r"[a-fA-F0-9]{64}", sha256.strip()):
            raise ValueError("SHA-256 must contain 64 hexadecimal characters, or leave it blank.")
        content.update(sha256=sha256.strip().lower(), sha256_verification="user-supplied; not independently verified")
    if transfer_task_id:
        content["transfer_task_id"] = uuid_text(transfer_task_id)
    subject = "urn:pcl:dataset:" + str(uuid.uuid5(uuid.NAMESPACE_URL, collection_id + ":" + data_path))
    return {"ingest_type": "GMetaEntry", "ingest_data": {
        "subject": subject, "visible_to": ["urn:globus:groups:id:" + group_id], "content": content}}


def validate_document(document):
    """Do not accept public visibility or arbitrary JSON as a catalog write."""
    entry = document["ingest_data"]
    prefix = "urn:globus:groups:id:"
    visible = entry["visible_to"]
    if len(visible) != 1 or not visible[0].startswith(prefix):
        raise ValueError("Catalog writes must be restricted to one explicit Globus group; public is not supported.")
    group = uuid_text(visible[0][len(prefix):])
    content = entry["content"]
    fields = ("collection_id", "data_path", "title", "session_id", "instrument", "sample_id",
              "acquired_utc", "sha256", "transfer_task_id")
    rebuilt = entry_document(group, **{key: content[key] for key in fields if key in content})
    if entry["subject"] != rebuilt["ingest_data"]["subject"]:
        raise ValueError("Catalog subject does not match the collection/path.")
    return rebuilt


class CatalogSubmissionUncertain(RuntimeError):
    def __init__(self, record_path):
        self.record_path = Path(record_path)
        super().__init__("Catalog submission is uncertain, not INDEXED. Inspect the saved request and Search tasks before updating this same subject. Record: " + str(record_path))


class CatalogService:
    def __init__(self, search_client, transfer_client, record_root):
        self.search = search_client
        # Index creation has no idempotency key. Do not let SDK transport retries
        # repeat a write after an ambiguous timeout (SDK default is five retries).
        self.search.retry_config.max_retries = 0
        self.transfer = transfer_client
        self.root = Path(record_root)

    def index_info(self, index_id):
        return dict(self.search.get_index(uuid_text(index_id)).data)

    def create_test_index(self, name):
        # Explicit UI confirmation is required by the caller. Never auto-create on startup.
        return dict(self.search.create_index(text(name, "index name", True, 128),
                    "PCL instrument metadata catalog; raw files remain on VT ARC").data)

    def list_indexes(self):
        return [dict(index) for index in self.search.index_list()]

    def list_directory(self, collection_id, path):
        """Read-only remote picker listing. Never upload, rename, or delete."""
        collection_id = uuid_text(collection_id)
        path = str(PurePosixPath(collection_path(path)))
        if collection_id == ARC_COLLECTION and (path == "/projects" or path.startswith("/projects/")):
            raise ValueError("ARC Globus paths start /pcl_photonics/..., not /projects/....")
        result = self.transfer.operation_ls(collection_id, path=path, show_hidden=False).data
        items = []
        raw = result["DATA"]
        for item in raw:
            name = item.get("name", "")
            if (not isinstance(name, str) or not name or name in (".", "..") or "/" in name or "\\" in name
                    or any(ord(ch) < 32 for ch in name)):
                raise ValueError("Invalid filename returned by the remote collection.")
            if item.get("type") not in ("file", "dir") or item.get("link_target"):
                continue
            items.append(dict(name=name, type=item["type"], size=item.get("size")))
        items.sort(key=lambda item: (item["type"] != "dir", item["name"].casefold()))
        return dict(path=path, items=items, truncated=int(result.get("total", len(raw))) > len(raw))

    def register(self, index_id, document):
        index_id = uuid_text(index_id)
        document = validate_document(document)
        content = document["ingest_data"]["content"]
        task_id = content.get("transfer_task_id")
        if task_id:
            task = self.transfer.get_task(task_id).data
            if (task.get("status") != "SUCCEEDED" or task.get("type") != "TRANSFER"
                    or task.get("destination_endpoint_id") != content["collection_id"]):
                raise ValueError("The linked transfer must currently be SUCCEEDED and target this collection.")
            content["transfer_checksum_verification"] = bool(task.get("verify_checksum"))
        stat = dict(self.transfer.operation_stat(content["collection_id"], path=content["data_path"]).data)
        if stat.get("type") not in ("file", "dir") or stat.get("link_target"):
            raise ValueError("Choose a regular remote file or directory, not a symbolic link.")
        content.update(data_type=stat["type"], remote_exists_checked_utc=now())
        if stat["type"] == "file":
            size = int(stat["size"])
            if size < 0:
                raise ValueError("Invalid remote file size.")
            content["size_bytes"] = size
        # Persist the exact request BEFORE POST. No tokens/headers are stored.
        path = self.root / ("registration_" + uuid.uuid4().hex) / "record.json"
        record = dict(kind="globus-catalog-registration", index_id=index_id, state="SUBMITTING",
                      created_utc=now(), document=document, task_id=None)
        save_json(path, record)
        try:
            reply = dict(self.search.ingest(index_id, document).data)
            record.update(task_id=uuid_text(reply["task_id"]), state="PENDING")
            save_json(path, record)
        except Exception as exc:
            record.update(state="SUBMISSION_UNCERTAIN", error=safe_error(exc))
            try:
                save_json(path, record)
            except OSError:
                pass
            raise CatalogSubmissionUncertain(path) from exc
        return path, record

    def check_registration(self, path):
        record = read_json(path)
        if record.get("kind") != "globus-catalog-registration" or not record.get("task_id"):
            raise ValueError("This is not a submitted catalog task. Inspect uncertain submissions manually.")
        result = dict(self.search.get_task(uuid_text(record["task_id"])).data)
        if result.get("index_id") != record["index_id"] or result.get("task_id") != record["task_id"]:
            raise ValueError("Search task does not match the saved index/task.")
        record.update(state="INDEXED" if result["state"] == "SUCCESS" else result["state"],
                      last_checked_utc=now(), last_status=result)
        save_json(path, record)
        return Path(path), record

    def query(self, index_id, query, offset=0, limit=50):
        if not isinstance(offset, int) or not 0 <= offset <= 9950 or limit != 50:
            raise ValueError("Search pages must stay within the first 10,000 subjects.")
        result = dict(self.search.post_search(uuid_text(index_id), {
            "q": text(query, "query", limit=2048) or "*", "advanced": False,
            "limit": limit, "offset": offset}).data)
        rows = []
        for subject in result.get("gmeta", []):
            # Support both current and older official Search result envelopes.
            entries = subject.get("entries")
            contents = ([entry.get("content", {}) for entry in entries] if entries is not None
                        else subject.get("content", []))
            for content in contents:
                if isinstance(content, dict):
                    rows.append(dict(subject=subject.get("subject", ""), content=content))
        return dict(rows=rows, total=result.get("total", 0), offset=offset,
                    has_next=bool(result.get("has_next_page", offset + result.get("count", 0) < result.get("total", 0))))
