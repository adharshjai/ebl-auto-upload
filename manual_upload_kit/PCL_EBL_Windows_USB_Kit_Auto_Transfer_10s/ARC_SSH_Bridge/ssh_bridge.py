"""Small OpenSSH adapter. Authentication stays in the user's terminal."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import shutil
import subprocess
import sys
import uuid

ROOT = Path(__file__).resolve().parent
TRANSFER_HOST = "datatransfer.arc.vt.edu"
LOGIN_HOST = "tinkercliffs1.arc.vt.edu"
DEFAULT_PARENT = "/projects/pcl_photonics/raman_ssh_test"
SSH_OPTIONS = ["-o", "ConnectTimeout=15", "-o", "ConnectionAttempts=1",
               "-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=3"]


def display_command(argv):
    return subprocess.list2cmdline(argv) if os.name == "nt" else shlex.join(argv)


def user_name(value):
    value = value.strip()
    if not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", value) or value == "root":
        raise ValueError("Enter your VT PID, for example wenxuan18 (without @vt.edu).")
    return value


def remote_parent(value):
    value = value.strip().rstrip("/")
    parts = PurePosixPath(value).parts
    if (not re.fullmatch(r"/[A-Za-z0-9_./-]+", value)
            or ".." in parts or "." in value.split("/")
            or len(parts) < 3 or parts[1] not in ("projects", "home")):
        raise ValueError("Use a Linux path such as /projects/pcl_photonics/raman_ssh_test. "
                         "Globus /C/... paths and website URLs are not SSH paths.")
    return str(PurePosixPath(value))


def inspect_source(value):
    if value is None or not str(value).strip():
        raise ValueError("Choose an existing file or completed scan folder.")
    path = Path(value).expanduser().absolute()
    if not path.exists():
        raise ValueError("Choose an existing file or completed scan folder.")
    files, pending, total = [], [path], 0
    while pending:
        item = pending.pop()
        if item.is_symlink() or (hasattr(item, "is_junction") and item.is_junction()):
            raise ValueError("Choose actual files/folders, not links or junctions.")
        if item.is_dir():
            pending.extend(item.iterdir())
        elif item.is_file():
            total += item.stat().st_size
            files.append(str(item.relative_to(path)) if path.is_dir() else item.name)
        else:
            raise ValueError("Only regular files and directories can be uploaded.")
    if not files:
        raise ValueError("The selected folder has no files.")
    return {"source": str(path), "is_directory": path.is_dir(),
            "files": len(files), "bytes": total, "preview": sorted(files)[:30]}


def make_plan(action, username, parent=DEFAULT_PARENT, source=None, host=TRANSFER_HOST):
    if action not in ("login", "list", "upload", "check"):
        raise ValueError("Unknown action.")
    if host not in (TRANSFER_HOST, LOGIN_HOST):
        raise ValueError("Choose one of the supplied VT ARC hosts.")
    if action == "check":
        if host != TRANSFER_HOST:
            raise ValueError("Read-only dataset checks use the ARC data transfer host.")
        return make_check_plan(username, parent)
    plan = {"action": action, "username": user_name(username), "host": host}
    if action == "login":
        return plan
    plan["parent"] = remote_parent(parent)
    if action == "upload":
        if host != TRANSFER_HOST:
            raise ValueError("Uploads use the ARC data transfer host.")
        plan["local"] = inspect_source(source)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        slug = re.sub(r"[^A-Za-z0-9_-]", "_", Path(source).name)[:60] or "raman"
        plan["run_directory"] = f"{plan['parent']}/{slug}_{stamp}_{uuid.uuid4().hex[:8]}"
        plan["uploaded_path"] = plan["run_directory"] + "/" + Path(source).name
    return plan


def make_check_plan(username, path):
    """Read-only existence/readability check of one specific ARC dataset."""
    path = str(path).strip().rstrip('/')
    if (not path.startswith('/projects/') or len(path) > 4096 or '\\' in path
            or any(ord(ch) < 32 for ch in path) or '..' in path.split('/')
            or '.' in path.split('/') or len(PurePosixPath(path).parts) < 4):
        raise ValueError('Choose one dataset under /projects/<project>/<dataset>.')
    return dict(action='check', username=user_name(username), host=TRANSFER_HOST,
                parent=str(PurePosixPath(path)))


def make_manual_plan(username, parent, source):
    """The simple UI does exactly mkdir -p, followed by scp to that folder."""
    local = inspect_source(source)
    parent = remote_parent(parent)
    return {"action": "upload", "manual": True, "username": user_name(username),
            "host": TRANSFER_HOST, "parent": parent, "local": local,
            "uploaded_path": parent + "/" + Path(local["source"]).name}


def commands(plan):
    """Return argument vectors; never pass user input through a local shell."""
    target = f"{plan['username']}@{plan['host']}"
    options = [*SSH_OPTIONS]
    if plan.get("batch"):
        options += ["-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes"]
    ssh = ["ssh", *options, target]
    if plan["action"] == "login":
        return [ssh]
    if plan["action"] == "list":
        return [ssh + ["ls -la -- " + shlex.quote(plan["parent"])]]
    if plan["action"] == "check":
        path = shlex.quote(plan['parent'])
        command = (f"if ! test -e {path}; then printf '%s\\n' 'ARC path missing or inaccessible'; exit 44; fi; "
                   f"if ! test -r {path}; then printf '%s\\n' 'ARC path is not readable'; exit 45; fi; "
                   f"LC_ALL=C stat --printf='Type: %F\\nSize (bytes): %s\\nModified: %y\\n' -- {path}")
        return [ssh + [command]]
    parent = shlex.quote(plan["parent"])
    if plan.get("manual"):
        scp = ["scp", *options]
        if plan["local"]["is_directory"]:
            scp.append("-r")
        scp += [plan["local"]["source"], target + ":" + plan["parent"] + "/"]
        return [ssh + ["mkdir -p -- " + parent], scp]
    run = shlex.quote(plan["run_directory"])
    # Reserve a fresh directory atomically. A failed/partial run is retained;
    # another upload receives a new run directory instead of overwriting it.
    prepare = (f"mkdir -p -- {parent} && mkdir -- {run} && "
               f"test -w {run} && printf '%s\\n' {run}")
    scp = ["scp", *options]
    if plan["local"]["is_directory"]:
        scp.append("-r")
    scp += [plan["local"]["source"], target + ":" + plan["run_directory"] + "/"]
    return [ssh + [prepare], scp]


def save_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(value, indent=2, ensure_ascii=False), encoding="utf-8")
    temp.replace(path)


def execute(plan, record_path, runner=subprocess.run):
    # Revalidate data from disk immediately before performing any operation.
    if plan.get('action') == 'check':
        if plan.get('host') != TRANSFER_HOST:
            raise ValueError('Read-only checks use the ARC data transfer host.')
        plan = dict(make_check_plan(plan['username'], plan['parent']), batch=bool(plan.get('batch')))
    elif plan.get("manual"):
        checked = make_manual_plan(plan["username"], plan["parent"], plan["local"]["source"])
        if plan.get("host") != TRANSFER_HOST:
            raise ValueError("Manual uploads use the ARC data transfer host.")
        plan.update(checked)
    else:
        checked = make_plan(plan["action"], plan["username"], plan.get("parent", DEFAULT_PARENT),
                            plan.get("local", {}).get("source"), plan["host"])
    if plan["action"] == "upload" and not plan.get("manual"):
        if plan.get("snapshot_manifest"):
            from inbox import verify_snapshot
            verify_snapshot(checked["local"]["source"], plan["snapshot_manifest"])
        if (plan["run_directory"].rsplit("/", 1)[0] != checked["parent"]
                or not re.fullmatch(r"[A-Za-z0-9_-]+", plan["run_directory"].rsplit("/", 1)[1])):
            raise ValueError("Invalid upload directory.")
        plan["local"] = checked["local"]
        plan["uploaded_path"] = plan["run_directory"] + "/" + Path(plan["local"]["source"]).name
    record = {"plan": plan, "status": "RUNNING", "steps": [], "content_verified": False,
              "worker_pid": os.getpid()}
    save_json(record_path, record)
    try:
        for index, argv in enumerate(commands(plan)):
            print("\n" + display_command(argv), flush=True)
            print("Enter your password / complete Duo here if prompted. Password typing is invisible.", flush=True)
            # Inherit the terminal for host-key, password and Duo prompts. Do not
            # capture stdin/stdout or write terminal authentication text to logs.
            result = runner(argv, shell=False)
            record["steps"].append({"step": index + 1, "exit_code": result.returncode})
            if result.returncode != 0:
                record["status"] = "PREPARATION_FAILED" if plan["action"] == "upload" and index == 0 else "FAILED"
                record["message"] = "Command failed. Any partial remote upload is retained. Review the terminal error."
                if plan.get("batch"):
                    record["message"] = "Automatic SSH/SCP failed; check network, known host and approved key/agent authentication. No automatic retry."
                    record["diagnostic"] = (getattr(result, "stderr", "") or "")[-4000:]
                break
            if plan["action"] == "upload" and index == 0:
                record["status"] = "TRANSFERRING"
                save_json(record_path, record)
        else:
            record["status"] = ("TRANSFER_SUCCEEDED" if plan["action"] == "upload" else
                                "ARC_PATH_READABLE" if plan["action"] == "check" else "COMPLETED")
            record["message"] = ("SCP returned exit code 0. Independent checksum verification was not performed."
                                 if plan["action"] == "upload" else
                                 "ARC path exists and is readable by this VT account. This is not a checksum or completeness check."
                                 if plan["action"] == "check" else "SSH command completed.")
            if plan['action'] == 'check':
                record['checked_utc'] = datetime.now(timezone.utc).isoformat()
    except KeyboardInterrupt:
        record.update(status="INTERRUPTED", message="Interrupted. Partial data may remain on ARC.")
    except Exception as exc:
        record.update(status="FAILED", message=str(exc))
    save_json(record_path, record)
    print("\n" + record["status"] + ": " + record["message"], flush=True)
    if plan["action"] == "upload":
        print("ARC target: " + plan["uploaded_path"], flush=True)
    return record


def worker(plan_path, batch=False):
    plan = json.loads(Path(plan_path).read_text(encoding="utf-8"))
    plan["batch"] = batch
    result_path = Path(plan_path).with_name("result.json")
    for program in (("ssh", "scp") if plan['action'] == 'upload' else ("ssh",)):
        if not shutil.which(program):
            save_json(result_path, {"plan": plan, "status": "FAILED", "steps": [], "content_verified": False,
                      "message": program + " is missing. Install the OpenSSH client first."})
            return
    print("VT ARC SSH Raman Bridge\nUse VT campus network or VT VPN.", flush=True)
    if plan["action"] == "upload":
        print("Two connections are used: create the destination folder, then copy the data.\n"
              "You may be prompted for password / Duo twice.", flush=True)
    elif plan['action'] == 'check':
        print('READ-ONLY check of the selected ARC path. No files will be uploaded, modified or deleted.', flush=True)
    try:
        if batch:
            def runner(argv, shell=False):
                return subprocess.run(argv, shell=shell, stdin=subprocess.DEVNULL,
                                      capture_output=True, text=True, errors="replace")
            execute(plan, result_path, runner=runner)
            return
        execute(plan, result_path)
    except Exception as exc:
        save_json(result_path, {"plan": plan, "status": "FAILED", "steps": [], "content_verified": False, "message": str(exc)})
        print("FAILED: " + str(exc), flush=True)
    try:
        input("\nPress Enter to close this terminal...")
    except (EOFError, KeyboardInterrupt):
        pass


if __name__ == "__main__":
    worker(sys.argv[1], batch="--batch" in sys.argv[2:])
