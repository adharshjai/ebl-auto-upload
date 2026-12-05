"""The EBL bridge as an INTERSECT capability: what iHub sees and can call.

What it can do:
  - report jobs the EBL has written (they arrive in the inbox after each write)
  - emit `job_written` once per finished job, for the transfer service to pick up
  - copy a BEAMER design folder into the folder the EBL reads jobs from

What it can't do: start, stop or change a write. A person runs the EBL.
"""

# No `from __future__ import annotations` here: the SDK reads these type hints at runtime.
import logging
import shutil
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import ClassVar

from intersect_sdk import (
    IntersectBaseCapabilityImplementation,
    IntersectCapabilityError,
    IntersectEventDefinition,
    intersect_message,
    intersect_status,
)
from pydantic import BaseModel, Field

from .jobfiles import EBLJob, JobSummary, read_job
from .settings import BridgeSettings
from .watcher import FolderWatcher

log = logging.getLogger(__name__)

_BAD_NAME_CHARS = set('\\/:*?"<>|') | {chr(c) for c in range(32)}


class BridgeError(IntersectCapabilityError):
    """An error the caller sees in full. The SDK hides the text of any other exception."""


class JobRef(BaseModel):
    job_id: str = Field(min_length=1, max_length=200, description='Job folder name, from list_written_jobs or list_designs')


class StageResult(BaseModel):
    job_id: str
    destination: str
    files_copied: int
    bytes_copied: int
    staged_at: datetime


class BridgeStatus(BaseModel):
    inbox: str
    inbox_reachable: bool
    watching: bool
    jobs_in_inbox: int
    last_scan_at: datetime | None = None
    last_job_written: str | None = None
    last_job_written_at: datetime | None = None
    staging_enabled: bool
    last_error: str | None = None


def _child(root: Path, job_id: str) -> Path:
    """Resolve a job folder inside root, refusing anything that could escape it."""
    if job_id in {'.', '..'} or set(job_id) & _BAD_NAME_CHARS or job_id != job_id.strip():
        raise BridgeError(f'Not a valid job folder name: {job_id!r}')
    path = (root / job_id).resolve()
    if path.parent != root.resolve():
        raise BridgeError(f'Not a valid job folder name: {job_id!r}')
    return path


class EBLBridgeCapability(IntersectBaseCapabilityImplementation):
    intersect_sdk_capability_name = 'EBLBridge'
    intersect_sdk_events: ClassVar[dict[str, IntersectEventDefinition]] = {
        'job_written': IntersectEventDefinition(event_type=EBLJob),
        'design_staged': IntersectEventDefinition(event_type=StageResult),
    }

    def __init__(self, settings: BridgeSettings) -> None:
        super().__init__()
        self.settings = settings
        self.watcher = FolderWatcher(
            settings.inbox,
            settings.state_dir / 'announced.json',
            settings.quiet_seconds,
        )
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_scan_at: datetime | None = None
        self._last_job: tuple[str, datetime] | None = None
        self._last_error: str | None = None
        self._stage_lock = threading.Lock()

    # ---- watcher ---------------------------------------------------------

    def start_watching(self) -> None:
        """Pass this as post_startup_callback so no event goes out before the service is up."""
        self._thread = threading.Thread(target=self._watch_loop, name='ebl-inbox-watcher', daemon=True)
        self._thread.start()

    def stop_watching(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=10)

    def _watch_loop(self) -> None:
        log.info('Watching %s every %ss (quiet period %ss)', self.settings.inbox, self.settings.interval_seconds, self.settings.quiet_seconds)
        while not self._stop.is_set():
            self.scan_once()
            self._stop.wait(self.settings.interval_seconds)

    def scan_once(self) -> list[EBLJob]:
        """One pass of the watcher. Emits job_written for every newly finished folder."""
        announced = []
        try:
            for folder in self.watcher.scan():
                job = read_job(folder)
                self.intersect_sdk_emit_event('job_written', job)
                self.watcher.mark_announced(folder)
                self._last_job = (job.job_id, datetime.now(timezone.utc))
                log.info('job_written: %s (%d files, %d bytes)', job.job_id, len(job.files), job.total_bytes)
                announced.append(job)
            self._last_error = None
        except Exception as e:  # keep watching; report it in status
            self._last_error = f'{type(e).__name__}: {e}'
            log.exception('Inbox scan failed')
        self._last_scan_at = datetime.now(timezone.utc)
        return announced

    # ---- what iHub can call ---------------------------------------------

    @intersect_status()
    def status(self) -> BridgeStatus:
        """Health of the bridge: is the inbox reachable, is the watcher running, what arrived last."""
        return BridgeStatus(
            inbox=str(self.settings.inbox),
            inbox_reachable=self.settings.inbox.is_dir(),
            watching=bool(self._thread and self._thread.is_alive()),
            jobs_in_inbox=len(self.watcher.child_folders()),
            last_scan_at=self._last_scan_at,
            last_job_written=self._last_job[0] if self._last_job else None,
            last_job_written_at=self._last_job[1] if self._last_job else None,
            staging_enabled=self.settings.staging_enabled,
            last_error=self._last_error,
        )

    @intersect_message()
    def list_written_jobs(self) -> list[JobSummary]:
        """Jobs the EBL has written, newest first."""
        return self._summaries(self.settings.inbox)

    @intersect_message()
    def get_written_job(self, ref: JobRef) -> EBLJob:
        """Full details of one written job: files, layers, beam current, doses."""
        return self._read(self.settings.inbox, ref.job_id)

    @intersect_message()
    def list_designs(self) -> list[JobSummary]:
        """BEAMER job folders ready to send to the EBL, newest first."""
        self._require_staging()
        return self._summaries(self.settings.designs_folder)

    @intersect_message()
    def stage_design(self, ref: JobRef) -> StageResult:
        """Copy one design folder into the EBL's job folder. This does not start a write."""
        self._require_staging()
        source = self._existing(self.settings.designs_folder, ref.job_id)
        job = read_job(source)
        if not any(f.name.lower().endswith('.jdf') for f in job.files) or not any(f.name.lower().endswith('.sdf') for f in job.files):
            raise BridgeError(f'{ref.job_id} needs at least one .jdf and one .sdf file.')
        queue = self.settings.ebl_queue_folder
        destination = _child(queue, ref.job_id)
        with self._stage_lock:
            if destination.exists():
                raise BridgeError(f'{ref.job_id} is already in the EBL job folder. Remove it there first.')
            partial = destination.with_name(destination.name + '.partial')
            if partial.exists():
                shutil.rmtree(partial)
            shutil.copytree(source, partial)
            partial.rename(destination)  # the EBL side never sees a half-copied folder
        result = StageResult(
            job_id=ref.job_id,
            destination=str(destination),
            files_copied=len(job.files),
            bytes_copied=job.total_bytes,
            staged_at=datetime.now(timezone.utc),
        )
        self.intersect_sdk_emit_event('design_staged', result)
        log.info('design_staged: %s -> %s', ref.job_id, destination)
        return result

    # ---- helpers ---------------------------------------------------------

    def _require_staging(self) -> None:
        if not self.settings.staging_enabled:
            raise BridgeError('Staging is off. Set designs_folder and ebl_queue_folder in the bridge config.')

    def _existing(self, root: Path, job_id: str) -> Path:
        path = _child(root, job_id)
        if not path.is_dir():
            raise BridgeError(f'No job folder named {job_id!r}.')
        return path

    def _read(self, root: Path, job_id: str) -> EBLJob:
        return read_job(self._existing(root, job_id))

    def _summaries(self, root: Path) -> list[JobSummary]:
        if not root.is_dir():
            raise BridgeError(f'Folder not reachable: {root}')
        folders = [p for p in root.iterdir() if p.is_dir() and not p.name.startswith('.') and not p.name.endswith('.partial')]
        jobs = [read_job(p).summary() for p in folders]
        oldest = datetime.min.replace(tzinfo=timezone.utc)
        return sorted(jobs, key=lambda j: j.modified_at or oldest, reverse=True)
