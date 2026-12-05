"""Data-only contracts for the optional, read-only PclAgent integration."""
import hashlib
import math
from pathlib import PurePosixPath
import re
from urllib.parse import urlencode
from uuid import UUID

ARC = "8e804f3a-5bac-4b6d-9836-bcd5b9c133ec"
FILE_SCHEMA = "pcl-agent-file-v1"
FIELDS = ("title", "session_id", "sample_id", "instrument", "data_path", "acquired_utc", "data_type",
          "archive_id", "member_path", "filename", "extension", "simulation", "magnification", "relative_dose",
          "dose_uc_cm2", "target_cd_nm", "pitch_nm", "printed_cd_nm", "pixel_size_nm", "size_bytes", "sha256")


def project_path(value):
    if not isinstance(value, str) or not value.startswith("/pcl_photonics/") or len(value) > 4096:
        raise ValueError("An ARC project dataset path is required.")
    if any(ord(c) < 32 for c in value) or "\\" in value or any(p in (".", "..", "") for p in value.split("/")[1:]):
        raise ValueError("Invalid ARC project path.")
    return value


def file_reference(value):
    """Canonical reference for one member; never trust a stored URL or subject."""
    ident = str(UUID(value["archive_id"]))
    member = value["member_path"]
    if not isinstance(member, str) or len(member) > 4096 or not member.startswith(ident + "/"):
        raise ValueError("Invalid archive member.")
    if "\\" in member or any(ord(c) < 32 for c in member) or any(p in (".", "..", "") for p in member.split("/")):
        raise ValueError("Invalid archive member.")
    collection = value.get("archive_collection", value.get("collection_id"))
    if collection != ARC:
        raise ValueError("This Bridge only uses the configured VT ARC Projects collection.")
    archive = project_path(value["archive_path"])
    path = PurePosixPath(archive)
    if path.name != ident + ".tar.gz" or path.parent.name != ident or path.parent.parent.name != "pcl-agent":
        raise ValueError("Archive path does not match its run ID.")
    checksum = value.get("sha256", "")
    if not isinstance(checksum, str) or not re.fullmatch(r"[a-f0-9]{64}", checksum):
        raise ValueError("Archive member checksum is missing.")
    relative = member.split("/", 1)[1]
    subject = "urn:pcl-agent:file:" + ident + ":" + hashlib.sha256(relative.encode()).hexdigest()
    url = "https://app.globus.org/file-manager?" + urlencode(dict(origin_id=ARC, origin_path=str(path.parent)))
    return dict(archive_id=ident, member_path=member, archive_path=archive, collection_id=ARC,
                sha256=checksum, subject=subject, open_url=url)


def metadata_evidence(rows):
    evidence = []
    for row in rows[:12]:
        content = row.get("content", row)
        if not isinstance(content, dict):
            continue
        try:
            if content.get("pcl_schema") == FILE_SCHEMA:
                ref = file_reference(content)
                if row.get("subject") != ref["subject"]:
                    continue
                location = ref["member_path"]
                title = content.get("filename") or "Archive member"
                kind = "archive_metadata"
            else:
                if content.get("collection_id") != ARC:
                    continue
                location = project_path(content.get("data_path"))
                parent = str(PurePosixPath(location).parent) if content.get("data_type") == "file" else location
                ref = dict(open_url="https://app.globus.org/file-manager?" + urlencode(dict(origin_id=ARC, origin_path=parent)))
                title, kind = content.get("title", "Experiment record"), "dataset_metadata"
            clean = {key: content[key] for key in FIELDS if key in content and isinstance(content[key], (str, int, float, bool, type(None)))}
            if any(isinstance(v, str) and len(v) > 4096 for v in clean.values()):
                continue
            if any(isinstance(v, float) and not math.isfinite(v) for v in clean.values()):
                continue
            evidence.append(dict(label=f"G{len(evidence)+1}", kind=kind, title=str(title)[:512],
                                 location=location, open_url=ref["open_url"], metadata=clean))
        except (ValueError, TypeError, KeyError):
            continue
    return evidence


def authorize_report(client, index_id, candidate):
    """Recheck each local passage's file visibility with THIS web user's token."""
    ref = file_reference(candidate)
    reply = client.get_subject(str(UUID(index_id)), ref["subject"]).data
    if reply.get("subject") != ref["subject"]:
        return None
    for entry in reply.get("entries", []):
        content = entry.get("content", {})
        try:
            if content.get("pcl_schema") == FILE_SCHEMA and file_reference(content) == ref:
                return ref
        except (ValueError, TypeError, KeyError):
            continue
    return None
