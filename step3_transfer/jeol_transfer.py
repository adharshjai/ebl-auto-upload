"""Step 3: copy one BEAMER / visualJob export from this Windows PC to the JEOL Linux PC,
and copy files back from the JEOL PC when you need them.

It only reads and writes files in the two folders named in the config. It never runs a
command on the JEOL PC; compiling the job is step 4.

    python jeol_transfer.py probe [host]                  which of SSH (22) / FTP (21) answers
    python jeol_transfer.py check                         log in and look at the two remote folders
    python jeol_transfer.py plan  <folder>                show what would be sent, send nothing
    python jeol_transfer.py send  <folder>                send the job
    python jeol_transfer.py list  job|pattern             list the files in one remote folder
    python jeol_transfer.py fetch job|pattern <dest> ...  copy files from the JEOL PC to this PC
"""
from __future__ import annotations

import argparse
import base64
import ftplib
import getpass
import hashlib
import io
import json
import os
import posixpath
import re
import socket
import stat
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_CONFIG = HERE / "config.local.json"
KNOWN_HOSTS = HERE / "known_hosts.local"
PASSWORD_ENV = "JEOL_PASSWORD"
CHUNK = 1 << 16

DEFAULTS = {
    "protocol": "",
    "host": "",
    "port": None,
    "username": "",
    "key_file": "",
    "remote_pattern_dir": "",
    "remote_job_dir": "",
    "pattern_extensions": [".v30"],
    "job_extensions": [".jdf", ".sdf", ".jdi"],
    "convert_line_endings": True,
    "timeout_seconds": 30,
    "receipts_dir": "",
}
# Upload order: the schedule file goes last, so step 4 never finds an .sdf whose parts are missing.
ORDER = {".jdi": 1, ".jdf": 2, ".sdf": 3}
SAFE_NAME = re.compile(r"^[A-Za-z0-9._-]+$")
REMOTE_DIRS = {"job": "remote_job_dir", "pattern": "remote_pattern_dir"}


class TransferError(Exception):
    """A problem the operator can act on. The message is shown as is."""


# ---------------------------------------------------------------- config

def load_config(path: str | os.PathLike = DEFAULT_CONFIG) -> dict:
    path = Path(path)
    if not path.is_file():
        raise TransferError(f"Config not found: {path}\nCopy config.example.json to config.local.json and fill it in.")
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except ValueError as exc:
        raise TransferError(f"{path.name} is not valid JSON: {exc}") from None
    unknown = sorted(set(raw) - set(DEFAULTS))
    if unknown:
        raise TransferError(f"{path.name} has unknown settings: {', '.join(unknown)}")
    cfg = {**DEFAULTS, **raw}
    if cfg["protocol"] not in ("sftp", "ftp"):
        raise TransferError('Set "protocol" to "sftp" or "ftp" (run the probe command to see which one answers).')
    for key in ("host", "username", "remote_pattern_dir", "remote_job_dir"):
        if not isinstance(cfg[key], str) or not cfg[key].strip():
            raise TransferError(f'Set "{key}" in {path.name}.')
    for key in ("remote_pattern_dir", "remote_job_dir"):
        if not cfg[key].startswith("/"):
            raise TransferError(f'"{key}" must be a full Linux path that starts with "/".')
        cfg[key] = cfg[key].rstrip("/") or "/"
    cfg["port"] = int(cfg["port"] or (22 if cfg["protocol"] == "sftp" else 21))
    for key in ("pattern_extensions", "job_extensions"):
        cfg[key] = [e.lower() if e.startswith(".") else "." + e.lower() for e in cfg[key]]
    return cfg


def get_password(cfg: dict, interactive: bool = True) -> str | None:
    password = os.environ.get(PASSWORD_ENV)
    if password:
        return password
    if cfg["protocol"] == "sftp" and cfg["key_file"]:
        return None
    if interactive and sys.stdin and sys.stdin.isatty():
        return getpass.getpass(f"Password for {cfg['username']}@{cfg['host']}: ")
    raise TransferError(f"No password. Set the {PASSWORD_ENV} environment variable.")


# ---------------------------------------------------------------- job folder

@dataclass
class Item:
    local: Path
    remote: str
    text: bool
    size: int = 0
    sha256: str = ""


def _quoted_names(path: Path) -> list[tuple[str, str]]:
    """(keyword, quoted name) for each non-comment line of a .jdf / .sdf file."""
    found = []
    for line in path.read_text(encoding="latin-1").splitlines():
        line = line.split(";", 1)[0]
        words = line.split()
        for name in re.findall(r"'([^']*)'", line):
            found.append((words[0].upper() if words else "", name))
    return found


def build_plan(folder: str | os.PathLike, cfg: dict) -> tuple[list[Item], list[str]]:
    """Decide which files go where. Raises TransferError if the job is not complete."""
    folder = Path(folder)
    if not folder.is_dir():
        raise TransferError(f"Not a folder: {folder}")
    items, skipped, problems = [], [], []
    for path in sorted(p for p in folder.iterdir() if p.is_file()):
        ext = path.suffix.lower()
        if ext in cfg["pattern_extensions"]:
            items.append(Item(path, posixpath.join(cfg["remote_pattern_dir"], path.name), False))
        elif ext in cfg["job_extensions"]:
            items.append(Item(path, posixpath.join(cfg["remote_job_dir"], path.name), True))
        else:
            skipped.append(path.name)
    names = {i.local.name for i in items}
    by_lower: dict[str, str] = {}
    for item in items:
        name, path = item.local.name, item.local
        if not SAFE_NAME.match(name):
            problems.append(f"{name}: only letters, digits, '.', '_' and '-' are allowed in file names")
        if by_lower.setdefault(name.lower(), name) != name:
            problems.append(f"{name} and {by_lower[name.lower()]} differ only by upper/lower case")
        if path.stat().st_size == 0:
            problems.append(f"{name} is empty")
        elif item.text and b"\0" in path.read_bytes():
            problems.append(f"{name} should be a text file but holds binary data")
    for wanted in (".sdf", ".jdf", *cfg["pattern_extensions"][:1]):
        if not any(i.local.suffix.lower() == wanted for i in items):
            problems.append(f"no {wanted} file in the folder")

    def need(name: str, source: str) -> None:
        if name in names:
            return
        twin = by_lower.get(name.lower())
        hint = f" (found {twin}; Linux file names are case sensitive)" if twin else ""
        problems.append(f"{source} refers to {name}, which is not in the folder{hint}")

    for item in items:
        ext = item.local.suffix.lower()
        if ext == ".sdf":
            for keyword, name in _quoted_names(item.local):
                if keyword == "JDF":
                    need(name if name.lower().endswith(".jdf") else name + ".jdf", item.local.name)
        elif ext == ".jdf":
            for _, name in _quoted_names(item.local):
                if Path(name).suffix.lower() in (*cfg["pattern_extensions"], ".jdi"):
                    need(name, item.local.name)
    if problems:
        raise TransferError(f"{folder.name} is not ready to send:\n  - " + "\n  - ".join(dict.fromkeys(problems)))
    items.sort(key=lambda i: (ORDER.get(i.local.suffix.lower(), 0), i.local.name))
    return items, skipped


@dataclass
class RemoteFile:
    name: str
    size: int            # -1 if the server cannot say
    mtime: float | None  # seconds since 1970, None if the server cannot say


def _safe_local_name(name: str) -> bool:
    return bool(SAFE_NAME.match(name)) and name.strip(".") != ""


class _HashingWriter:
    """File-like wrapper that counts and hashes the bytes the downloader writes."""

    def __init__(self, fobj):
        self.fobj, self.count, self.digest = fobj, 0, hashlib.sha256()

    def write(self, data: bytes) -> int:
        self.count += len(data)
        self.digest.update(data)
        return self.fobj.write(data)


class _HashingReader:
    """File-like wrapper that counts and hashes the bytes the uploader reads."""

    def __init__(self, fobj):
        self.fobj, self.count, self.digest = fobj, 0, hashlib.sha256()

    def read(self, n: int = -1) -> bytes:
        data = self.fobj.read(n)
        self.count += len(data)
        self.digest.update(data)
        return data


def _open_payload(item: Item, convert: bool):
    if item.text and convert:
        return io.BytesIO(item.local.read_bytes().replace(b"\r\n", b"\n"))
    return item.local.open("rb")


# ---------------------------------------------------------------- backends

def _host_entry(cfg: dict) -> str:
    return cfg["host"] if cfg["port"] == 22 else f"[{cfg['host']}]:{cfg['port']}"


def _paramiko():
    try:
        import paramiko
    except ImportError:
        raise TransferError("SFTP needs the paramiko package. Run Setup_Step3.cmd (or: pip install paramiko).") from None
    return paramiko


class SftpBackend:
    def __init__(self, cfg: dict, password: str | None):
        paramiko = _paramiko()
        self.client = paramiko.SSHClient()
        self.client.load_system_host_keys()
        if KNOWN_HOSTS.is_file():
            self.client.load_host_keys(str(KNOWN_HOSTS))
        self.client.set_missing_host_key_policy(paramiko.RejectPolicy())
        try:
            self.client.connect(
                cfg["host"], cfg["port"], cfg["username"], password=password,
                key_filename=cfg["key_file"] or None, timeout=cfg["timeout_seconds"],
                allow_agent=False, look_for_keys=False,
            )
            self.sftp = self.client.open_sftp()
        except paramiko.AuthenticationException:
            raise TransferError("The JEOL PC refused the user name or password.") from None
        except paramiko.SSHException as exc:
            if "known_hosts" in str(exc) or "not found in" in str(exc):
                raise TransferError(
                    "This PC has not been told to trust the JEOL PC's SSH key yet.\n"
                    "Run:  check --trust-host   and compare the fingerprint with the JEOL PC."
                ) from None
            raise TransferError(f"SSH problem: {exc}") from None

    def size(self, path: str) -> int | None:
        try:
            return self.sftp.stat(path).st_size
        except FileNotFoundError:
            return None

    def is_dir(self, path: str) -> bool:
        try:
            return stat.S_ISDIR(self.sftp.stat(path).st_mode)
        except FileNotFoundError:
            return False

    def count(self, path: str) -> int:
        return len(self.sftp.listdir(path))

    def listdir(self, path: str) -> list[RemoteFile]:
        return [RemoteFile(a.filename, a.st_size if a.st_size is not None else -1, a.st_mtime)
                for a in self.sftp.listdir_attr(path) if stat.S_ISREG(a.st_mode or 0)]

    def get(self, path: str, fobj) -> None:
        self.sftp.getfo(path, fobj)

    def put(self, fobj, path: str) -> None:
        self.sftp.putfo(fobj, path, confirm=False)

    def remote_hash(self, path: str) -> tuple[int, str]:
        digest, count = hashlib.sha256(), 0
        with self.sftp.open(path, "rb") as remote:
            while data := remote.read(CHUNK):
                digest.update(data)
                count += len(data)
        return count, digest.hexdigest()

    def rename(self, old: str, new: str) -> None:
        self.sftp.rename(old, new)

    def remove(self, path: str) -> None:
        self.sftp.remove(path)

    def close(self) -> None:
        self.client.close()


class FtpBackend:
    def __init__(self, cfg: dict, password: str | None):
        self.ftp = ftplib.FTP()
        try:
            self.ftp.connect(cfg["host"], cfg["port"], timeout=cfg["timeout_seconds"])
            self.ftp.login(cfg["username"], password or "")
            self.ftp.voidcmd("TYPE I")
        except ftplib.error_perm as exc:
            raise TransferError(f"The JEOL PC refused the FTP login: {exc}") from None

    def size(self, path: str) -> int | None:
        """Bytes, None if the file is not there, -1 if it is there but the server cannot say how big."""
        try:
            return self.ftp.size(path)
        except ftplib.error_perm as exc:
            if str(exc).startswith("550"):
                return None
        try:
            listing = self.ftp.nlst(posixpath.dirname(path))
        except ftplib.error_perm:
            listing = []
        return -1 if posixpath.basename(path) in {posixpath.basename(n) for n in listing} else None

    def is_dir(self, path: str) -> bool:
        try:
            self.ftp.cwd(path)
            return True
        except ftplib.error_perm:
            return False

    def count(self, path: str) -> int:
        try:
            return len(self.ftp.nlst(path))
        except ftplib.error_perm:  # some servers answer 550 for an empty folder
            return 0

    def listdir(self, path: str) -> list[RemoteFile]:
        try:
            found = []
            for name, facts in self.ftp.mlsd(path, facts=["type", "size", "modify"]):
                if facts.get("type", "").lower() != "file":
                    continue
                mtime = None
                if facts.get("modify"):
                    try:
                        mtime = datetime.strptime(facts["modify"][:14], "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc).timestamp()
                    except ValueError:
                        pass
                found.append(RemoteFile(posixpath.basename(name), int(facts.get("size", -1)), mtime))
            return found
        except ftplib.error_perm:
            pass  # an older server without MLSD: names, then one SIZE each
        try:
            names = self.ftp.nlst(path)
        except ftplib.error_perm:  # some servers answer 550 for an empty folder
            return []
        found = []
        for name in names:
            base = posixpath.basename(name)
            if base in ("", ".", ".."):
                continue
            try:
                size = self.ftp.size(posixpath.join(path, base))
            except ftplib.error_perm:
                continue  # a folder, or something SIZE cannot read
            found.append(RemoteFile(base, size if size is not None else -1, None))
        return found

    def get(self, path: str, fobj) -> None:
        self.ftp.retrbinary("RETR " + path, fobj.write, blocksize=CHUNK)

    def put(self, fobj, path: str) -> None:
        self.ftp.storbinary("STOR " + path, fobj, blocksize=CHUNK)

    def remote_hash(self, path: str) -> tuple[int, str]:
        digest, count = hashlib.sha256(), [0]

        def take(data: bytes) -> None:
            digest.update(data)
            count[0] += len(data)

        self.ftp.retrbinary("RETR " + path, take, blocksize=CHUNK)
        return count[0], digest.hexdigest()

    def rename(self, old: str, new: str) -> None:
        self.ftp.rename(old, new)

    def remove(self, path: str) -> None:
        self.ftp.delete(path)

    def close(self) -> None:
        try:
            self.ftp.quit()
        except (OSError, ftplib.Error):
            self.ftp.close()


def connect(cfg: dict, password: str | None):
    try:
        return (SftpBackend if cfg["protocol"] == "sftp" else FtpBackend)(cfg, password)
    except (OSError, EOFError) as exc:
        raise TransferError(
            f"Cannot reach {cfg['host']} port {cfg['port']} ({cfg['protocol']}): {exc}\n"
            "Check the network cable / IP address, then run the probe command."
        ) from None


# ---------------------------------------------------------------- commands

def probe(host: str, ports=(22, 21), timeout: float = 4.0, log=print) -> dict[int, str | None]:
    """Try to open each port. Returns {port: greeting text, or None if closed}."""
    result: dict[int, str | None] = {}
    for port in ports:
        try:
            with socket.create_connection((host, port), timeout=timeout) as sock:
                sock.settimeout(timeout)
                try:
                    banner = sock.recv(200).decode("latin-1").strip().splitlines()[0]
                except (OSError, IndexError):
                    banner = ""
            result[port] = banner
        except OSError as exc:
            result[port] = None
            log(f"  port {port}: closed ({exc})")
            continue
        kind = "SSH, use protocol sftp" if banner.startswith("SSH-") else "FTP, use protocol ftp" if banner[:3] == "220" else "open"
        log(f"  port {port}: {kind}   {banner}")
    return result


def fetch_host_key(cfg: dict):
    """Ask the JEOL PC for its SSH key. Returns (key, fingerprint). Saves nothing."""
    paramiko = _paramiko()
    try:
        with socket.create_connection((cfg["host"], cfg["port"]), timeout=cfg["timeout_seconds"]) as sock:
            transport = paramiko.Transport(sock)
            try:
                transport.start_client(timeout=cfg["timeout_seconds"])
                key = transport.get_remote_server_key()
            finally:
                transport.close()
    except paramiko.SSHException as exc:
        raise TransferError(f"SSH problem: {exc}") from None
    fingerprint = "SHA256:" + base64.b64encode(hashlib.sha256(key.asbytes()).digest()).decode().rstrip("=")
    return key, fingerprint


def save_host_key(cfg: dict, key) -> None:
    paramiko = _paramiko()
    keys = paramiko.HostKeys(str(KNOWN_HOSTS)) if KNOWN_HOSTS.is_file() else paramiko.HostKeys()
    keys.add(_host_entry(cfg), key.get_name(), key)
    keys.save(str(KNOWN_HOSTS))


def host_is_trusted(cfg: dict) -> bool:
    """True if this PC has saved an SSH key for the JEOL PC."""
    if not KNOWN_HOSTS.is_file():
        return False
    return _paramiko().HostKeys(str(KNOWN_HOSTS)).lookup(_host_entry(cfg)) is not None


def trust_host(cfg: dict, log=print, ask=input) -> None:
    key, fingerprint = fetch_host_key(cfg)
    log(f"{cfg['host']} shows this SSH key:\n  {key.get_name()} {fingerprint}")
    log("Compare it on the JEOL PC with:  for f in /etc/ssh/ssh_host_*_key.pub; do ssh-keygen -lf $f; done")
    if ask("Type yes if they match: ").strip().lower() != "yes":
        raise TransferError("Key not saved.")
    save_host_key(cfg, key)
    log(f"Saved to {KNOWN_HOSTS.name}.")


def check(cfg: dict, password: str | None, log=print) -> None:
    backend = connect(cfg, password)
    try:
        log(f"Logged in to {cfg['host']} as {cfg['username']} ({cfg['protocol']}).")
        for label, key in (("patterns", "remote_pattern_dir"), ("job files", "remote_job_dir")):
            if not backend.is_dir(cfg[key]):
                raise TransferError(f"The folder for {label} does not exist on the JEOL PC: {cfg[key]}")
            log(f"  {label}: {cfg[key]}  ({backend.count(cfg[key])} entries)")
    finally:
        backend.close()


def describe(items: list[Item], skipped: list[str], cfg: dict, log=print) -> None:
    for item in items:
        note = "text, CRLF -> LF" if item.text and cfg["convert_line_endings"] else "text" if item.text else "binary"
        log(f"  {item.local.name:<44} -> {item.remote}   [{note}, {item.local.stat().st_size} bytes]")
    if skipped:
        log("  stays on this PC: " + ", ".join(skipped))


def _receipts_dir(cfg: dict) -> Path:
    if cfg["receipts_dir"]:
        return Path(cfg["receipts_dir"])
    base = os.environ.get("LOCALAPPDATA")
    return Path(base) / "EBL_Step3" / "receipts" if base else Path.home() / ".ebl_step3" / "receipts"


def send(folder, cfg: dict, password: str | None, overwrite: bool = False, verify: str = "size", log=print) -> dict:
    """Send one job folder. Returns the receipt. Raises TransferError on any problem."""
    folder = Path(folder).resolve()
    items, skipped = build_plan(folder, cfg)
    backend = connect(cfg, password)
    done: list[str] = []
    try:
        for key in ("remote_pattern_dir", "remote_job_dir"):
            if not backend.is_dir(cfg[key]):
                raise TransferError(f"Folder does not exist on the JEOL PC: {cfg[key]}")
        existing = [i for i in items if backend.size(i.remote) is not None]
        if existing and not overwrite:
            raise TransferError(
                "Nothing was sent. These files are already on the JEOL PC:\n  - "
                + "\n  - ".join(i.remote for i in existing)
                + "\nRename the job, or add --overwrite if you mean to replace them."
            )
        for item in items:
            part = item.remote + ".part"
            try:
                with _open_payload(item, cfg["convert_line_endings"]) as fobj:
                    reader = _HashingReader(fobj)
                    backend.put(reader, part)
                item.size, item.sha256 = reader.count, reader.digest.hexdigest()
                remote_size = backend.size(part)
                if verify == "hash" or remote_size in (None, -1):
                    if backend.remote_hash(part) != (item.size, item.sha256):
                        raise TransferError(f"{item.local.name}: the copy on the JEOL PC does not match what was sent.")
                elif remote_size != item.size:
                    raise TransferError(f"{item.local.name}: sent {item.size} bytes but the JEOL PC holds {remote_size}.")
                if item in existing:
                    backend.remove(item.remote)
                backend.rename(part, item.remote)
            except Exception:
                try:
                    backend.remove(part)
                except Exception:
                    pass
                raise
            done.append(item.remote)
            log(f"  sent {item.local.name} ({item.size} bytes)")
    except TransferError as exc:
        if done:
            raise TransferError(f"{exc}\nAlready on the JEOL PC from this run:\n  - " + "\n  - ".join(done)) from None
        raise
    except (OSError, EOFError, ftplib.Error) as exc:
        note = ("\nAlready on the JEOL PC from this run:\n  - " + "\n  - ".join(done)) if done else ""
        raise TransferError(f"Transfer stopped: {exc}{note}") from None
    finally:
        backend.close()

    stamp = datetime.now(timezone.utc)
    receipt = {
        "direction": "send",
        "job_folder": str(folder),
        "sent_at_utc": stamp.isoformat(timespec="seconds"),
        "host": cfg["host"],
        "protocol": cfg["protocol"],
        "username": cfg["username"],
        "verified_by": verify,
        "schedule_files": [i.local.name for i in items if i.local.suffix.lower() == ".sdf"],
        "files": [
            {
                "name": i.local.name,
                "remote": i.remote,
                "bytes": i.size,
                "sha256": i.sha256,
                "line_endings": "crlf_to_lf" if i.text and cfg["convert_line_endings"] else "unchanged",
            }
            for i in items
        ],
        "not_sent": skipped,
    }
    return _write_receipt(cfg, receipt, f"{folder.name}_{stamp.strftime('%Y%m%dT%H%M%SZ')}")


def _write_receipt(cfg: dict, receipt: dict, stem: str) -> dict:
    out = _receipts_dir(cfg)
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"{stem}.json"
    path.write_text(json.dumps(receipt, indent=2), encoding="utf-8")
    receipt["receipt_path"] = str(path)
    return receipt


# ---------------------------------------------------------------- the other way: JEOL PC to this PC

def remote_dir(cfg: dict, which: str) -> str:
    if which not in REMOTE_DIRS:
        raise TransferError('Choose the remote folder: "job" or "pattern".')
    return cfg[REMOTE_DIRS[which]]


def list_remote(cfg: dict, password: str | None, which: str) -> tuple[str, list[RemoteFile]]:
    """The files (not folders) in one of the two remote folders, sorted by name."""
    folder = remote_dir(cfg, which)
    backend = connect(cfg, password)
    try:
        if not backend.is_dir(folder):
            raise TransferError(f"Folder does not exist on the JEOL PC: {folder}")
        return folder, sorted(backend.listdir(folder), key=lambda f: f.name)
    except (OSError, EOFError, ftplib.Error) as exc:
        raise TransferError(f"Could not list {folder}: {exc}") from None
    finally:
        backend.close()


def fetch(cfg: dict, password: str | None, which: str, names: list[str] | None, dest,
          overwrite: bool = False, log=print) -> dict:
    """Copy files from one remote folder into a folder on this PC, byte for byte.

    names=None fetches every file in the remote folder. Nothing is written if a name is
    missing on the JEOL PC, unsafe for Windows, or (without overwrite) already in dest.
    """
    folder = remote_dir(cfg, which)
    dest = Path(dest)
    if not dest.is_dir():
        raise TransferError(f"Not a folder on this PC: {dest}")
    dest = dest.resolve()
    backend = connect(cfg, password)
    done: list[str] = []
    got: list[dict] = []
    try:
        if not backend.is_dir(folder):
            raise TransferError(f"Folder does not exist on the JEOL PC: {folder}")
        listing = {f.name: f for f in backend.listdir(folder)}
        names = sorted(listing) if names is None else list(dict.fromkeys(names))
        if not names:
            raise TransferError(f"Nothing to fetch: {folder} holds no files." if not listing else "Pick at least one file.")
        problems = [f"{n}: not in {folder} on the JEOL PC" for n in names if n not in listing]
        lower: dict[str, str] = {}
        for n in names:
            if not _safe_local_name(n):
                problems.append(f"{n}: only letters, digits, '.', '_' and '-' can be fetched")
            elif lower.setdefault(n.lower(), n) != n:
                problems.append(f"{n} and {lower[n.lower()]} differ only by upper/lower case; Windows treats them as one file")
        if problems:
            raise TransferError("Nothing was fetched:\n  - " + "\n  - ".join(problems))
        existing = [n for n in names if (dest / n).exists()]
        if existing and not overwrite:
            raise TransferError(
                f"Nothing was fetched. These files are already in {dest}:\n  - "
                + "\n  - ".join(existing)
                + "\nPick another folder, or add --overwrite if you mean to replace them."
            )
        for name in names:
            remote, target, part = posixpath.join(folder, name), dest / name, dest / (name + ".part")
            try:
                with part.open("wb") as fobj:
                    writer = _HashingWriter(fobj)
                    backend.get(remote, writer)
                expected = listing[name].size
                if expected >= 0 and writer.count != expected:
                    raise TransferError(f"{name}: the JEOL PC lists {expected} bytes but {writer.count} arrived.")
                os.replace(part, target)
            except BaseException:
                part.unlink(missing_ok=True)
                raise
            done.append(str(target))
            got.append({"name": name, "remote": remote, "local": str(target),
                        "bytes": writer.count, "sha256": writer.digest.hexdigest()})
            log(f"  got {name} ({writer.count} bytes)")
    except TransferError as exc:
        if done:
            raise TransferError(f"{exc}\nAlready on this PC from this run:\n  - " + "\n  - ".join(done)) from None
        raise
    except (OSError, EOFError, ftplib.Error) as exc:
        note = ("\nAlready on this PC from this run:\n  - " + "\n  - ".join(done)) if done else ""
        raise TransferError(f"Transfer stopped: {exc}{note}") from None
    finally:
        backend.close()

    stamp = datetime.now(timezone.utc)
    receipt = {
        "direction": "fetch",
        "remote_folder": folder,
        "local_folder": str(dest),
        "fetched_at_utc": stamp.isoformat(timespec="seconds"),
        "host": cfg["host"],
        "protocol": cfg["protocol"],
        "username": cfg["username"],
        "verified_by": "size",
        "files": got,
    }
    return _write_receipt(cfg, receipt, f"fetch_{which}_{stamp.strftime('%Y%m%dT%H%M%SZ')}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Step 3: copy an EBL job from this PC to the JEOL Linux PC.")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG))
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("probe", help="see which of SSH (22) and FTP (21) the JEOL PC answers on")
    p.add_argument("host", nargs="?")
    p = sub.add_parser("check", help="log in and look at the two remote folders")
    p.add_argument("--trust-host", action="store_true", help="SFTP, first time only: save the JEOL PC's SSH key")
    p = sub.add_parser("plan", help="show what would be sent")
    p.add_argument("folder")
    p = sub.add_parser("send", help="send a job folder")
    p.add_argument("folder")
    p.add_argument("--overwrite", action="store_true", help="replace files that are already on the JEOL PC")
    p.add_argument("--verify", choices=("size", "hash"), default="size",
                   help="hash reads every file back and compares it (slower, stronger)")
    p = sub.add_parser("list", help="list the files in one remote folder")
    p.add_argument("which", choices=tuple(REMOTE_DIRS))
    p = sub.add_parser("fetch", help="copy files from the JEOL PC to a folder on this PC")
    p.add_argument("which", choices=tuple(REMOTE_DIRS))
    p.add_argument("dest", help="an existing folder on this PC")
    p.add_argument("names", nargs="*", help="file names in the remote folder")
    p.add_argument("--all", action="store_true", help="fetch every file in the remote folder")
    p.add_argument("--overwrite", action="store_true", help="replace files that are already in dest")
    args = parser.parse_args(argv)
    try:
        if args.command == "probe":
            host = args.host or load_config(args.config)["host"]
            print(f"Probing {host} ...")
            if not any(v is not None for v in probe(host).values()):
                raise TransferError("Neither port answers. Check the cable, the IP address and the JEOL PC's firewall.")
            return 0
        cfg = load_config(args.config)
        if args.command == "plan":
            items, skipped = build_plan(args.folder, cfg)
            print(f"Would send {len(items)} files to {cfg['host']} ({cfg['protocol']}):")
            describe(items, skipped, cfg)
        elif args.command == "check":
            if args.trust_host:
                if cfg["protocol"] != "sftp":
                    raise TransferError("--trust-host only applies to sftp.")
                trust_host(cfg)
            check(cfg, get_password(cfg))
        elif args.command == "list":
            folder, files = list_remote(cfg, get_password(cfg), args.which)
            print(f"{folder} on {cfg['host']}: {len(files)} files")
            for f in files:
                when = datetime.fromtimestamp(f.mtime).strftime("%Y-%m-%d %H:%M") if f.mtime else "?"
                print(f"  {f.name:<44} {when:<16} {f.size if f.size >= 0 else '?':>10} bytes")
        elif args.command == "fetch":
            if bool(args.names) == args.all:
                raise TransferError("Name the files to fetch, or add --all (not both).")
            receipt = fetch(cfg, get_password(cfg), args.which, None if args.all else args.names,
                            args.dest, args.overwrite)
            print(f"Done. {len(receipt['files'])} files in {receipt['local_folder']}")
            print(f"Receipt: {receipt['receipt_path']}")
        else:
            items, skipped = build_plan(args.folder, cfg)
            print(f"Sending {len(items)} files to {cfg['host']} ({cfg['protocol']}):")
            describe(items, skipped, cfg)
            receipt = send(args.folder, cfg, get_password(cfg), args.overwrite, args.verify)
            print(f"Done. Receipt: {receipt['receipt_path']}")
            print("Schedule file(s) for step 4: " + ", ".join(receipt["schedule_files"]))
        return 0
    except TransferError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    except (OSError, EOFError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Stopped.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
