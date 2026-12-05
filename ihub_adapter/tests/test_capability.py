from contextlib import closing
import unittest

from intersect_sdk import IntersectCapabilityError

from ebl_ihub.capability import EblUploadCapability, ListJobsRequest
from ebl_ihub.settings import AdapterConfig

from helpers import ARC, KIT, Laptop

TASK = "5b6f1d0e-2a41-11f0-9c7a-0affd1a7b0c3"


class Capture:
    """Stands in for the SDK's event observer, so events go through the real emit path."""

    def __init__(self, capability):
        self.events = []
        getattr(capability, "__intersect_sdk_observers__").append(self)

    def _on_observe_event(self, name, value, capability_name):
        self.events.append((name, value))

    def names(self):
        return [name for name, _ in self.events]


class Events(unittest.TestCase):
    def setUp(self):
        self.laptop = Laptop()
        self.cap = self.make()
        self.seen = Capture(self.cap)

    def tearDown(self):
        self.laptop.close()

    def make(self):
        return EblUploadCapability(self.laptop.kit, self.laptop.adapter_state, poll_seconds=1)

    def test_full_life_of_a_job(self):
        old = self.laptop.publish(self.laptop.add_example_job("already_here"))
        self.cap.poll_once()  # first run: silent baseline
        self.assertEqual(self.seen.events, [])

        name = self.laptop.add_example_job()
        job = self.laptop.publish(name)
        self.cap.poll_once()
        self.assertEqual(self.seen.names(), ["job_ready"])
        ready = self.seen.events[0][1]
        self.assertEqual((ready.job_id, ready.folder, ready.stage), (job, name, "READY"))
        self.assertEqual(ready.ebl.machine_types, ["JBX-8100FS"])
        self.assertIsNone(ready.globus_task)

        self.cap.poll_once()  # nothing changed, nothing sent
        self.assertEqual(len(self.seen.events), 1)

        self.laptop.set_stage(job, "SUBMITTING")
        self.cap.poll_once()
        self.assertEqual(len(self.seen.events), 1)

        self.laptop.write_receipt(job, name)
        self.laptop.set_stage(job, "ACTIVE", task=TASK)
        self.cap.poll_once()
        started = self.seen.events[-1]
        self.assertEqual(started[0], "transfer_started")
        self.assertEqual(started[1].globus_task, TASK)
        self.assertEqual(started[1].arc_path, f"/pcl_photonics/ebl/{name}")

        self.laptop.set_stage(job, "TRANSFERRED")
        self.laptop.set_stage(job, "DONE", record="ds-123")
        self.cap.poll_once()
        name_, archived = self.seen.events[-1]
        self.assertEqual(name_, "job_archived")
        self.assertEqual(archived.dataset_id, "ds-123")
        self.assertEqual(archived.destination_collection, ARC)
        self.assertEqual(archived.globus_link,
                         f"https://app.globus.org/file-manager?origin_id={ARC}&origin_path=/pcl_photonics/ebl/{name}/")
        self.assertEqual(archived.ebl.jdf[0].job_name, "SQ32_LSEL")
        self.assertEqual(self.seen.names(), ["job_ready", "transfer_started", "job_archived"])
        self.assertNotIn(old, [value.job_id for _, value in self.seen.events])

        # The payload must serialize to JSON for iHub and never carry file bytes.
        text = archived.model_dump_json()
        self.assertLess(len(text), 8000)
        self.assertNotIn("PYTHONNODE", text)

    def test_restart_does_not_repeat(self):
        self.cap.poll_once()
        job = self.laptop.publish(self.laptop.add_example_job())
        self.cap.poll_once()
        restarted = self.make()
        again = Capture(restarted)
        restarted.poll_once()
        self.assertEqual(again.events, [])
        self.laptop.set_stage(job, "ACTIVE", task=TASK)
        restarted.poll_once()
        self.assertEqual(again.names(), ["transfer_started"])

    def test_events_wait_while_disconnected(self):
        self.cap.poll_once()
        self.laptop.publish(self.laptop.add_example_job())
        connected = [False]
        self.cap.can_emit = lambda: connected[0]
        self.cap.poll_once()
        self.assertEqual(self.seen.events, [])
        connected[0] = True
        self.cap.poll_once()
        self.assertEqual(self.seen.names(), ["job_ready"])

    def test_failed_and_review_carry_clean_errors(self):
        self.cap.poll_once()
        first = self.laptop.publish(self.laptop.add_example_job("a"))
        second = self.laptop.publish(self.laptop.add_example_job("b"))
        self.cap.poll_once()
        self.laptop.set_stage(first, "FAILED", task=TASK, error="FAILED")
        self.laptop.set_stage(second, "REVIEW", error=f"File changed while being read: {self.laptop.inbox}/b/x.v30")
        self.cap.poll_once()
        got = {value.job_id: (name, value.error) for name, value in self.seen.events[2:]}
        self.assertEqual(got[first], ("job_failed", "Globus transfer FAILED."))
        self.assertEqual(got[second][0], "needs_review")
        self.assertNotIn(str(self.laptop.inbox), got[second][1])

    def test_watch_mode_job_can_vanish(self):
        self.cap.poll_once()
        job = self.laptop.publish(self.laptop.add_example_job())
        self.cap.poll_once()
        with closing(self.laptop.journal()) as db:
            db.execute("DELETE FROM jobs WHERE id=?", (job,))
        self.cap.poll_once()
        self.assertEqual(self.seen.names(), ["job_ready"])

    def test_no_inbox_sends_nothing(self):
        self.laptop.write_kit_config(inbox="")
        self.assertEqual(self.cap.poll_once(), [])


class Messages(unittest.TestCase):
    def setUp(self):
        self.laptop = Laptop()
        self.cap = EblUploadCapability(self.laptop.kit, self.laptop.adapter_state)

    def tearDown(self):
        self.laptop.close()

    def test_status(self):
        job = self.laptop.publish(self.laptop.add_example_job())
        self.laptop.set_stage(job, "DONE", record="ds-1")
        status = self.cap.status()
        self.assertEqual(status.jobs_by_stage["DONE"], 1)
        self.assertTrue(status.mark_ready_available)
        self.assertEqual(status.watcher, "unknown")  # not Windows
        self.assertIsNone(status.problem)
        self.assertLess(len(status.model_dump_json()), 2000)

    def test_status_without_inbox(self):
        self.laptop.write_kit_config(inbox="")
        status = self.cap.status()
        self.assertFalse(status.mark_ready_available)
        self.assertIn("choose-folder", status.problem)

    def test_list_jobs(self):
        a = self.laptop.publish(self.laptop.add_example_job("a"))
        b = self.laptop.publish(self.laptop.add_example_job("b"))
        c = self.laptop.publish(self.laptop.add_example_job("c"))
        self.laptop.set_stage(a, "DONE", record="ds-a")
        listed = self.cap.list_jobs(ListJobsRequest())
        self.assertEqual([j.job_id for j in listed], [c, b, a])  # unfinished first, newest first
        self.assertEqual(listed[2].dataset_id, "ds-a")
        self.assertEqual([j.job_id for j in self.cap.list_jobs(ListJobsRequest(stage="DONE"))], [a])
        self.assertEqual(len(self.cap.list_jobs(ListJobsRequest(limit=1))), 1)

    def test_get_job_lists_files_with_hashes(self):
        name = self.laptop.add_example_job()
        job = self.laptop.publish(name)
        detail = self.cap.get_job(name)
        self.assertEqual(detail.job_id, job)
        self.assertEqual(self.cap.get_job(job).folder, name)
        files = {f.name: f for f in detail.files}
        self.assertEqual(files["SQ32_400nm_pitch.v30"].size, 253952)
        self.assertEqual(len(files["SQ32_400nm_pitch.v30"].sha256), 64)
        self.assertEqual(detail.ebl.eos_descriptions, ["200kV, 4th lens, 70nA, 130um Ap, 100nm, HT"])
        with self.assertRaises(IntersectCapabilityError):
            self.cap.get_job("missing")

    def test_mark_ready(self):
        name = self.laptop.add_example_job()
        result = self.cap.mark_ready(name)
        self.assertEqual((result.folder, result.file_count), (name, 10))
        self.assertTrue((self.laptop.inbox / result.marker).is_file())
        with self.assertRaisesRegex(IntersectCapabilityError, "not a path"):
            self.cap.mark_ready(str(self.laptop.inbox / name))
        self.laptop.write_kit_config(detection="folders")
        with self.assertRaisesRegex(IntersectCapabilityError, "folders mode"):
            self.cap.mark_ready(name)


class ServiceBuild(unittest.TestCase):
    """The SDK accepts the capability's schema, and the reconnect fix applies. No broker needed."""

    def test_build_service_and_patch(self):
        from ebl_ihub.__main__ import build_service
        laptop = Laptop()
        try:
            config = AdapterConfig(
                kit_folder=KIT, kit_config=laptop.kit_config, state_folder=laptop.adapter_state,
                poll_seconds=5, status_interval=60,
                hierarchy={"organization": "ornl", "facility": "pcl", "system": "ebl", "service": "ebl-upload"},
                broker={"protocol": "mqtt5.0", "host": "127.0.0.1", "port": 1, "username": "u"},
                password_env="X")
            service, cap = build_service(config, "pw")
            providers = service._control_plane_manager._control_providers
            self.assertTrue(providers[0]._connection.suppress_exceptions)
            self.assertIs(cap.can_emit.__self__, service)
            # Building the service already proved the SDK accepts every message and event schema.
        finally:
            laptop.close()


if __name__ == "__main__":
    unittest.main()
