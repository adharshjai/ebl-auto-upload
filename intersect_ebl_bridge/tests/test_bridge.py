import json
import shutil
from pathlib import Path

import pytest
from intersect_sdk import HierarchyConfig, get_schema_from_capability_implementations

from ebl_bridge.capability import BridgeError, EBLBridgeCapability, JobRef
from ebl_bridge.jobfiles import read_job
from ebl_bridge.settings import DEFAULT_HIERARCHY, BridgeSettings, load_settings
from ebl_bridge.watcher import FolderWatcher

EXAMPLE = Path(__file__).resolve().parents[2] / 'example_data' / '70nA_32SQ_design_20250205'


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class Recorder:
    """Stands in for the broker: collects emitted events."""

    def __init__(self) -> None:
        self.events: list[tuple[str, object]] = []

    def _on_observe_event(self, name, value, capability_name) -> None:
        self.events.append((name, value))


def make_bridge(tmp_path: Path, staging: bool = False) -> tuple[EBLBridgeCapability, Recorder]:
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    settings = BridgeSettings(inbox=inbox, state_dir=tmp_path / 'state', quiet_seconds=0, interval_seconds=1)
    if staging:
        settings.designs_folder = tmp_path / 'designs'
        settings.ebl_queue_folder = tmp_path / 'queue'
        settings.designs_folder.mkdir()
        settings.ebl_queue_folder.mkdir()
    bridge = EBLBridgeCapability(settings)
    recorder = Recorder()
    bridge.__intersect_sdk_observers__.append(recorder)
    return bridge, recorder


# ---- job files -------------------------------------------------------------


def test_reads_example_job():
    job = read_job(EXAMPLE)
    assert job.job_id == '70nA_32SQ_design_20250205'
    assert job.job_name == 'SQ32_LSEL'
    assert job.magazine == 'SQ32LSELE'
    assert job.substrate_inches == 4.0
    assert job.layer_count == 2
    assert job.beam_currents_na == [70.0]
    assert len(job.files) == 10
    assert job.total_bytes == sum(p.stat().st_size for p in EXAMPLE.iterdir())
    assert job.warnings == []

    first, second = job.layers
    assert first.pattern_files == ['SQ32_400nm_pitch.v30']
    assert (first.shot_pitch, first.resist) == (1600, [90.0, 1000.0])
    assert (first.eos_mode, first.eos_file, first.objective_aperture) == (8, '70nA_Ap6', 6)
    assert second.pattern_files == ['EBL_Marker_set.v30']
    assert (second.shot_pitch, second.resist) == (400, [1000.0, 1000.0])
    assert second.eos_description and '70nA' in second.eos_description


def test_folder_without_jdf_warns(tmp_path):
    (tmp_path / 'notes.txt').write_text('hi')
    job = read_job(tmp_path)
    assert job.layer_count == 0
    assert job.warnings == ['No .jdf file in this folder.']


def test_broken_jobdeck_is_a_warning(tmp_path):
    shutil.copy(EXAMPLE / 'SQ32_LSElectrode_4in_400nm_70nA.jdf', tmp_path)
    (tmp_path / 'broken.Jobdeck').write_text('<not xml')
    job = read_job(tmp_path)
    assert job.layer_count == 2
    assert job.substrate_inches == 4.0  # falls back to JOB/W
    assert any('broken.Jobdeck' in w for w in job.warnings)


# ---- watcher ---------------------------------------------------------------


def test_watcher_waits_for_quiet_and_survives_restart(tmp_path):
    inbox, state, clock = tmp_path / 'inbox', tmp_path / 'state.json', Clock()
    inbox.mkdir()
    (inbox / 'old_job').mkdir()
    (inbox / 'old_job' / 'a.jdf').write_text('x')

    watcher = FolderWatcher(inbox, state, quiet_seconds=10, clock=clock)
    assert watcher.scan() == []  # first run: existing folders count as old
    assert watcher.is_announced('old_job')

    new = inbox / 'new_job'
    new.mkdir()
    assert watcher.scan() == []  # empty folder: never ready
    (new / 'a.jdf').write_text('x')
    assert watcher.scan() == []  # first sighting
    clock.now += 5
    assert watcher.scan() == []  # not quiet long enough
    (new / 'b.v30').write_text('still arriving')
    clock.now += 6
    assert watcher.scan() == []  # changed: timer restarts
    clock.now += 10
    assert watcher.scan() == [new]
    watcher.mark_announced(new)
    clock.now += 10
    assert watcher.scan() == []

    restarted = FolderWatcher(inbox, state, quiet_seconds=10, clock=clock)
    clock.now += 100
    assert restarted.scan() == []
    assert restarted.is_announced('new_job')


# ---- capability ------------------------------------------------------------


def test_new_job_emits_job_written_once(tmp_path):
    bridge, recorder = make_bridge(tmp_path)
    assert bridge.scan_once() == []  # baseline on first run
    shutil.copytree(EXAMPLE, bridge.settings.inbox / EXAMPLE.name)
    assert bridge.scan_once() == []  # seen once
    jobs = bridge.scan_once()  # unchanged, quiet_seconds=0: ready
    assert [j.job_id for j in jobs] == [EXAMPLE.name]
    assert [(name, value.job_id) for name, value in recorder.events] == [('job_written', EXAMPLE.name)]
    assert bridge.scan_once() == []
    assert len(recorder.events) == 1

    status = bridge.status()
    assert status.inbox_reachable and status.jobs_in_inbox == 1
    assert status.last_job_written == EXAMPLE.name
    assert status.last_error is None


def test_list_and_get_written_jobs(tmp_path):
    bridge, _ = make_bridge(tmp_path)
    shutil.copytree(EXAMPLE, bridge.settings.inbox / 'job_a')
    summaries = bridge.list_written_jobs()
    assert [s.job_id for s in summaries] == ['job_a']
    assert summaries[0].beam_currents_na == [70.0]
    assert bridge.get_written_job(JobRef(job_id='job_a')).layer_count == 2
    with pytest.raises(BridgeError, match='No job folder'):
        bridge.get_written_job(JobRef(job_id='nope'))


@pytest.mark.parametrize('job_id', ['..', '.', '../state', 'a/b', 'a\\b', 'C:x', ' job_a', 'x\x00'])
def test_rejects_paths_outside_the_folder(tmp_path, job_id):
    bridge, _ = make_bridge(tmp_path, staging=True)
    shutil.copytree(EXAMPLE, bridge.settings.inbox / 'job_a')
    with pytest.raises(BridgeError, match='Not a valid'):
        bridge.get_written_job(JobRef(job_id=job_id))
    with pytest.raises(BridgeError, match='Not a valid'):
        bridge.stage_design(JobRef(job_id=job_id))


def test_stage_design_copies_and_refuses_duplicates(tmp_path):
    bridge, recorder = make_bridge(tmp_path, staging=True)
    shutil.copytree(EXAMPLE, bridge.settings.designs_folder / 'run1')
    assert [d.job_id for d in bridge.list_designs()] == ['run1']

    result = bridge.stage_design(JobRef(job_id='run1'))
    staged = bridge.settings.ebl_queue_folder / 'run1'
    assert sorted(p.name for p in staged.iterdir()) == sorted(p.name for p in EXAMPLE.iterdir())
    assert result.files_copied == 10
    assert not (bridge.settings.ebl_queue_folder / 'run1.partial').exists()
    assert recorder.events[-1][0] == 'design_staged'

    with pytest.raises(BridgeError, match='already in the EBL job folder'):
        bridge.stage_design(JobRef(job_id='run1'))


def test_stage_design_needs_jdf_and_sdf(tmp_path):
    bridge, _ = make_bridge(tmp_path, staging=True)
    (bridge.settings.designs_folder / 'half').mkdir()
    shutil.copy(EXAMPLE / 'SQ32_LSElectrode_4in_400nm_70nA.jdf', bridge.settings.designs_folder / 'half')
    with pytest.raises(BridgeError, match='.sdf'):
        bridge.stage_design(JobRef(job_id='half'))
    assert list(bridge.settings.ebl_queue_folder.iterdir()) == []


def test_staging_off_by_default(tmp_path):
    bridge, _ = make_bridge(tmp_path)
    assert bridge.status().staging_enabled is False
    with pytest.raises(BridgeError, match='Staging is off'):
        bridge.list_designs()
    with pytest.raises(BridgeError, match='Staging is off'):
        bridge.stage_design(JobRef(job_id='anything'))


def test_schema_is_valid_for_intersect(tmp_path):
    bridge, _ = make_bridge(tmp_path)
    schema = get_schema_from_capability_implementations([EBLBridgeCapability], HierarchyConfig(**DEFAULT_HIERARCHY))
    text = json.dumps(schema)
    for name in ('list_written_jobs', 'get_written_job', 'list_designs', 'stage_design', 'job_written', 'design_staged'):
        assert name in text


# ---- settings --------------------------------------------------------------


def write_config(tmp_path: Path, **overrides) -> Path:
    config = {'inbox': 'inbox', 'broker': {'host': 'localhost', 'port': 5672, 'protocol': 'amqp0.9.1', 'username': 'u'}}
    config.update(overrides)
    path = tmp_path / 'config.json'
    path.write_text(json.dumps(config))
    return path


def test_settings_resolve_relative_paths_and_read_password_from_env(tmp_path, monkeypatch):
    settings = load_settings(write_config(tmp_path))
    assert settings.inbox == tmp_path / 'inbox'
    assert settings.state_dir == tmp_path / 'state'
    assert settings.staging_enabled is False
    monkeypatch.delenv('EBL_BRIDGE_BROKER_PASSWORD', raising=False)
    with pytest.raises(ValueError, match='EBL_BRIDGE_BROKER_PASSWORD'):
        settings.broker_config()
    monkeypatch.setenv('EBL_BRIDGE_BROKER_PASSWORD', 'secret')
    assert settings.broker_config()['password'] == 'secret'


@pytest.mark.parametrize(
    ('overrides', 'message'),
    [
        ({'inbox': ''}, 'inbox'),
        ({'quiet_seconds': 2, 'interval_seconds': 5}, 'quiet_seconds'),
        ({'designs_folder': 'designs'}, 'both'),
        ({'designs_folder': 'same', 'ebl_queue_folder': 'same'}, 'different'),
    ],
)
def test_settings_reject_bad_config(tmp_path, overrides, message):
    with pytest.raises(ValueError, match=message):
        load_settings(write_config(tmp_path, **overrides))
