"""Optional: offer step 3 to INTERSECT / iHub as a service.

An orchestrator sends `EblJobTransfer.transfer_job` with the name of a folder
inside the outbox; this PC copies that job to the JEOL PC and answers with the
receipt. Settings: intersect.local.json. Secrets come from the environment:
JEOL_PASSWORD and INTERSECT_BROKER_PASSWORD.

    python intersect_service.py
"""
import json
import os
import sys
import threading
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

from intersect_sdk import (
    HierarchyConfig,
    IntersectBaseCapabilityImplementation,
    IntersectService,
    IntersectServiceConfig,
    default_intersect_lifecycle_loop,
    intersect_message,
    intersect_status,
)

import jeol_transfer as jt

HERE = Path(__file__).resolve().parent
BROKER_PASSWORD_ENV = "INTERSECT_BROKER_PASSWORD"


class TransferRequest(BaseModel):
    job_folder: str
    """Folder name inside the outbox, for example 70nA_32SQ_design_20250205."""
    overwrite: bool = False
    verify: Literal["size", "hash"] = "size"


class FileRecord(BaseModel):
    name: str
    remote: str
    bytes: int
    sha256: str


class TransferResult(BaseModel):
    ok: bool
    error: str = ""
    job_folder: str = ""
    schedule_files: list[str] = []
    files: list[FileRecord] = []
    receipt_path: str = ""


class TransferStatus(BaseModel):
    busy: bool
    jeol_host: str
    protocol: str
    last_job: str
    last_ok: bool


class EblJobTransferCapability(IntersectBaseCapabilityImplementation):
    intersect_sdk_capability_name = "EblJobTransfer"

    def __init__(self, cfg: dict, outbox: Path) -> None:
        super().__init__()
        self._cfg, self._outbox = cfg, outbox.resolve()
        self._lock = threading.Lock()
        self._last_job, self._last_ok = "", True

    @intersect_status
    def status(self) -> TransferStatus:
        return TransferStatus(
            busy=self._lock.locked(), jeol_host=self._cfg["host"], protocol=self._cfg["protocol"],
            last_job=self._last_job, last_ok=self._last_ok,
        )

    @intersect_message
    def transfer_job(self, request: TransferRequest) -> TransferResult:
        """Copy one job folder from the outbox to the JEOL PC."""
        if not self._lock.acquire(blocking=False):
            return TransferResult(ok=False, error="Another transfer is running.", job_folder=request.job_folder)
        try:
            folder = (self._outbox / request.job_folder).resolve()
            if folder == self._outbox or not folder.is_relative_to(self._outbox):
                raise jt.TransferError("job_folder must be a folder inside the outbox.")
            receipt = jt.send(folder, self._cfg, jt.get_password(self._cfg, interactive=False),
                              request.overwrite, request.verify)
            result = TransferResult(
                ok=True, job_folder=folder.name, schedule_files=receipt["schedule_files"],
                files=[FileRecord(**{k: f[k] for k in ("name", "remote", "bytes", "sha256")}) for f in receipt["files"]],
                receipt_path=receipt["receipt_path"],
            )
        except jt.TransferError as exc:
            result = TransferResult(ok=False, error=str(exc), job_folder=request.job_folder)
        finally:
            self._lock.release()
        self._last_job, self._last_ok = result.job_folder, result.ok
        return result


def load_settings(path: Path) -> tuple[Path, IntersectServiceConfig]:
    if not path.is_file():
        raise jt.TransferError(f"{path.name} not found. Copy intersect.example.json to {path.name} and fill it in.")
    raw = json.loads(path.read_text(encoding="utf-8-sig"))
    outbox = Path(raw.get("outbox") or "")
    if not raw.get("outbox") or not outbox.is_dir():
        raise jt.TransferError(f'Set "outbox" in {path.name} to an existing folder.')
    password = os.environ.get(BROKER_PASSWORD_ENV)
    if not password:
        raise jt.TransferError(f"Set the {BROKER_PASSWORD_ENV} environment variable.")
    config = IntersectServiceConfig(
        hierarchy=HierarchyConfig(**raw["hierarchy"]),
        brokers=[{**broker, "password": password} for broker in raw["brokers"]],
        data_stores=raw.get("data_stores") or {},
    )
    return outbox, config


def main() -> int:
    try:
        cfg = jt.load_config()
        outbox, config = load_settings(HERE / "intersect.local.json")
        jt.get_password(cfg, interactive=False)
    except jt.TransferError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    service = IntersectService([EblJobTransferCapability(cfg, outbox)], config)
    print(f"Step 3 service is up. Outbox: {outbox}. Press Ctrl+C to stop.")
    default_intersect_lifecycle_loop(service)
    return 0


if __name__ == "__main__":
    sys.exit(main())
