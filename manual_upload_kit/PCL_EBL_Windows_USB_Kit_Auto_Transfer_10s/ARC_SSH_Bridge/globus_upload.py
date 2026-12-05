"""Globus source mapping and preflight checks. No SSH/SCP subprocesses."""
from pathlib import Path, PurePosixPath, PureWindowsPath
import sys

from globus_transfer import TransferSpec, collection_path, uuid_text
from ssh_bridge import inspect_source

# A source collection belongs to a particular computer; configure it on site.
PC_COLLECTION = ""
ARC_COLLECTION = "8e804f3a-5bac-4b6d-9836-bcd5b9c133ec"
ARC_FOLDER = "/pcl_photonics/raman_globus_upload"


def defaults(platform=None):
    platform = platform or sys.platform
    return {"source_collection": PC_COLLECTION if platform == "win32" else "",
            "destination_collection": ARC_COLLECTION, "destination_folder": ARC_FOLDER,
            "platform": platform}


def source_mapping(local, platform=None):
    platform = platform or sys.platform
    if platform == "win32":
        path = PureWindowsPath(str(local))
        if not path.is_absolute() or len(path.drive) != 2 or path.drive[1] != ":":
            raise ValueError("Choose a local Windows drive path, not a network share.")
        return "/" + path.drive[0].upper() + "/" + "/".join(path.parts[1:])
    path = PurePosixPath(str(local))
    if not path.is_absolute():
        raise ValueError("Choose an absolute local path on this Mac.")
    return path.as_posix()


def make_spec(local, source_collection, destination_collection, destination_folder):
    info = inspect_source(local)
    parent = collection_path(destination_folder).rstrip("/")
    if uuid_text(destination_collection) == ARC_COLLECTION and parent.startswith("/projects/"):
        raise ValueError("This ARC Globus collection uses /pcl_photonics/..., not the SSH /projects/... path.")
    path = Path(info["source"])
    spec = TransferSpec(source_collection, destination_collection, source_mapping(path),
                        parent + "/" + path.name, recursive=info["is_directory"],
                        label=("Raman " + path.name)[:128]).validated()
    return spec, info


def local_files(local):
    info = inspect_source(local)
    root = Path(info["source"])
    files = sorted(root.rglob("*")) if root.is_dir() else [root]
    return {(p.relative_to(root).as_posix() if root.is_dir() else p.name): p.stat().st_size
            for p in files if p.is_file()}


def verify_source(service, local, spec):
    """Match names/sizes via Globus before requesting any transfer task."""
    before = local_files(local)
    client = service.ensure_client()
    remote = {}

    def listing(path):
        result = client.operation_ls(spec.source_collection, path=path, show_hidden=True).data
        entries = result["DATA"]
        if result.get("total", len(entries)) > len(entries):
            raise ValueError("The source listing was truncated. Use Globus File Manager for this large folder.")
        return entries

    def walk(path, prefix=""):
        for item in listing(path):
            name = item["name"]
            if name in (".", "..") or "/" in name or "\\" in name:
                raise ValueError("Invalid filename in the Globus source listing.")
            key = prefix + name
            if item.get("link_target"):
                raise ValueError("Linked source files are not supported.")
            if item["type"] == "dir":
                walk(str(PurePosixPath(path) / name), key + "/")
            elif item["type"] == "file":
                remote[key] = int(item["size"])
            else:
                raise ValueError("Unsupported source file type.")

    if spec.recursive:
        walk(spec.source_path)
    else:
        path = PurePosixPath(spec.source_path)
        matches = [item for item in listing(str(path.parent)) if item["name"] == path.name]
        if len(matches) != 1 or matches[0]["type"] != "file" or matches[0].get("link_target"):
            raise ValueError("The selected file is not accessible through the source Globus collection.")
        remote[path.name] = int(matches[0]["size"])
    if remote != before or local_files(local) != before:
        raise ValueError("Globus source names/sizes do not match the local selection, or files changed. Check Connection settings and wait for acquisition to finish.")
    return {"files": len(before), "bytes": sum(before.values()), "check": "names and sizes; not source-content hashes"}


def submit_checked(service, local, spec):
    verify_source(service, local, spec)
    return service.submit(spec)
