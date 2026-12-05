"""The iHub capability: status, list_jobs, get_job, mark_ready, and job events."""

from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import threading
from typing import Literal

from pydantic import BaseModel, Field

from intersect_sdk import (
    IntersectBaseCapabilityImplementation,
    IntersectCapabilityError,
    IntersectEventDefinition,
    intersect_message,
    intersect_status,
)

from . import __version__
from .ebl_files import job_details
from .kit import FINISHED, STAGES, Kit, KitProblem
from .tracker import EVENT_FOR_STAGE, StageTracker, job_reference

log = logging.getLogger("ebl_ihub")
MAX_FILES_LISTED = 5000


class EblLayer(BaseModel):
    layer: int
    pattern_file: str | None = None
    shot_pitch: int | None = Field(None, description="Raw JDF SHOT value, in the machine's grid units")
    dose_setting: str | None = Field(None, description="Raw JDF RESIST value. Sets the dose, not the resist material")
    area_dose_uc_cm2: float | None = Field(None, description="Base area dose in uC/cm2: the first RESIST value")
    eos_mode: int | None = None
    eos_file: str | None = None
    beam_current_na: float | None = None
    objective_aperture: int | None = None


class EblJob(BaseModel):
    file: str
    job_name: str | None = None
    wafer_inch: float | None = None
    layers: list[EblLayer] = []


class EblPattern(BaseModel):
    file: str
    pattern_id: str
    format: str
    created_local: str = Field(description="From the .v30 header, local time without a zone")


class EblDetails(BaseModel):
    """Read from the job's .jdf, .jdi, .v30, .Jobdeck and .ftxt files. Empty when not found."""
    jdf: list[EblJob] = []
    machine_types: list[str] = []
    patterns: list[EblPattern] = []
    eos_descriptions: list[str] = []
    beamer_versions: list[str] = []


def ebl_details(folder):
    try:
        return EblDetails.model_validate(job_details(folder))
    except ValueError:
        return EblDetails()


class JobEvent(BaseModel):
    job_id: str
    folder: str
    stage: str
    globus_task: str | None = None
    dataset_id: str | None = Field(None, description="Catalog dataset ID once archived")
    arc_path: str | None = Field(None, description="Collection path on ARC, from the Globus receipt")
    destination_collection: str | None = None
    globus_link: str | None = Field(None, description="Globus File Manager link to the archived folder")
    error: str | None = None
    ebl: EblDetails = EblDetails()
    observed_utc: str


class JobSummary(BaseModel):
    job_id: str
    folder: str
    stage: str
    globus_task: str | None = None
    dataset_id: str | None = None
    error: str | None = None


class JobFile(BaseModel):
    name: str
    size: int
    sha256: str


class JobDetail(JobSummary):
    arc_path: str | None = None
    destination_collection: str | None = None
    globus_link: str | None = None
    files: list[JobFile] = []
    files_truncated: bool = False
    ebl: EblDetails = EblDetails()


class ListJobsRequest(BaseModel):
    limit: int = Field(20, ge=1, le=500)
    stage: Literal["READY", "SUBMITTING", "ACTIVE", "TRANSFERRED", "DONE", "FAILED", "REVIEW"] | None = None


class MarkReadyResult(BaseModel):
    folder: str
    job_id: str
    marker: str
    file_count: int


class AdapterStatus(BaseModel):
    adapter_version: str
    watcher: Literal["running", "stopped", "unknown"]
    inbox: str | None
    detection: str
    mark_ready_available: bool
    jobs_by_stage: dict[str, int]
    waiting_folders: int
    problem: str | None


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _event_definition(doc):
    return IntersectEventDefinition(event_type=JobEvent, event_documentation=doc)


class EblUploadCapability(IntersectBaseCapabilityImplementation):
    intersect_sdk_capability_name = "EblUpload"
    intersect_sdk_events = {
        "job_ready": _event_definition("The kit queued a job folder for upload."),
        "transfer_started": _event_definition("Globus accepted the transfer task."),
        "job_archived": _event_definition("Files are on ARC and recorded in the catalog."),
        "job_failed": _event_definition("Globus reported the transfer failed or was cancelled."),
        "needs_review": _event_definition("Files changed after marking ready. A person must check the folder."),
    }

    def __init__(self, kit: Kit, state_root, poll_seconds=5.0, can_emit=None):
        super().__init__()
        self.kit = kit
        self.tracker = StageTracker(state_root)
        self.poll_seconds = poll_seconds
        self.can_emit = can_emit or (lambda: True)
        self._stop = threading.Event()
        self._thread = None
        self._last_problem = None

    # ---- polling --------------------------------------------------------------

    def start_polling(self):
        if self._thread is None:
            self._thread = threading.Thread(target=self._poll_loop, name="kit-journal-poll", daemon=True)
            self._thread.start()

    def stop_polling(self, *_):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=10)

    def _poll_loop(self):
        while not self._stop.is_set():
            try:
                self.poll_once()
                self._last_problem = None
            except Exception as exc:  # noqa: BLE001 - keep polling, log once per new problem
                if str(exc) != self._last_problem:
                    log.warning("Journal poll failed: %s", exc)
                    self._last_problem = str(exc)
            self._stop.wait(self.poll_seconds)

    def poll_once(self):
        """Send one event per new stage. Returns the events sent, for tests and logs."""
        if not self.can_emit():
            return []  # keep the old stages so these events go out after reconnect
        settings = self.kit.settings()
        if settings.state is None:
            return []
        rows = self.kit.jobs(settings.state)
        changes, commit = self.tracker.changes(rows, settings.state)
        sent = []
        for name, row in changes:
            payload = JobEvent(observed_utc=_now(), **job_reference(row, settings.state),
                               ebl=ebl_details(Path(settings.inbox) / row["folder"]))
            self.intersect_sdk_emit_event(name, payload)
            log.info("Event %s | %s | %s", name, row["folder"], row["id"])
            sent.append((name, payload))
        commit()
        return sent

    # ---- status and messages --------------------------------------------------

    @intersect_status()
    def status(self) -> AdapterStatus:
        settings = self.kit.settings()
        counts = dict.fromkeys(STAGES, 0)
        waiting = 0
        problem = settings.problem
        if settings.state is not None:
            try:
                for row in self.kit.jobs(settings.state):
                    counts[row["stage"]] = counts.get(row["stage"], 0) + 1
                waiting = len(self.kit.waiting_folders(settings.state))
            except KitProblem as exc:
                problem = str(exc)
        return AdapterStatus(
            adapter_version=__version__,
            watcher=Kit.watcher_state(settings.state),
            inbox=str(settings.inbox) if settings.inbox else None,
            detection=settings.detection,
            mark_ready_available=settings.inbox is not None and settings.detection == "markers",
            jobs_by_stage=counts,
            waiting_folders=waiting,
            problem=problem,
        )

    def _state(self):
        settings = self.kit.settings()
        if settings.state is None:
            raise IntersectCapabilityError(settings.problem or "The kit has no watch folder.")
        return settings

    @intersect_message()
    def list_jobs(self, request: ListJobsRequest) -> list[JobSummary]:
        """Newest jobs first. Unfinished jobs come before finished ones."""
        settings = self._state()
        try:
            rows = self.kit.jobs(settings.state)
        except KitProblem as exc:
            raise IntersectCapabilityError(str(exc)) from None
        if request.stage:
            rows = [row for row in rows if row["stage"] == request.stage]
        rows.sort(key=lambda row: (row["stage"] not in FINISHED, row["seq"]), reverse=True)
        return [JobSummary(**{k: v for k, v in job_reference(row, settings.state).items() if k in JobSummary.model_fields})
                for row in rows[:request.limit]]

    @intersect_message()
    def get_job(self, job: str) -> JobDetail:
        """Look up one job by job ID or folder name."""
        settings = self._state()
        try:
            row = self.kit.job(settings.state, job)
        except KitProblem as exc:
            raise IntersectCapabilityError(str(exc)) from None
        if row is None:
            raise IntersectCapabilityError("No job with that ID or folder name.")
        files = []
        try:
            inventory = json.loads(row["manifest"])["inventory"]["files"]
            for name, (size, digest) in sorted(inventory.items()):
                files.append(JobFile(name=name, size=size, sha256=digest))
        except (ValueError, KeyError, TypeError):
            pass
        detail = JobDetail(
            **job_reference(row, settings.state),
            files=files[:MAX_FILES_LISTED],
            files_truncated=len(files) > MAX_FILES_LISTED,
            ebl=ebl_details(Path(settings.inbox) / row["folder"]) if settings.inbox else EblDetails(),
        )
        return detail

    @intersect_message()
    def mark_ready(self, folder: str) -> MarkReadyResult:
        """Tell the kit a job folder is complete. Give the folder name only, as it appears in the watch folder."""
        try:
            marker, manifest = self.kit.mark_ready(folder)
        except KitProblem as exc:
            raise IntersectCapabilityError(str(exc)) from None
        log.info("Marked ready over iHub: %s | %s", marker.name, manifest["job_id"])
        return MarkReadyResult(folder=marker.name[:-len(self.kit.at.MARKER_SUFFIX)], job_id=manifest["job_id"],
                               marker=marker.name, file_count=len(manifest["inventory"]["files"]))


assert set(EVENT_FOR_STAGE.values()) == set(EblUploadCapability.intersect_sdk_events)
