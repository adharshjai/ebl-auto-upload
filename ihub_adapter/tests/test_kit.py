from contextlib import closing
import hashlib
import json
import os
import unittest

from ebl_ihub.kit import Kit, KitProblem, check_folder_name
from ebl_ihub.settings import ConfigProblem, load

from helpers import KIT, Laptop


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


class KitSettings(unittest.TestCase):
    def setUp(self):
        self.laptop = Laptop()

    def tearDown(self):
        self.laptop.close()

    def test_reads_inbox_and_state_like_the_kit(self):
        settings = self.laptop.kit.settings()
        self.assertEqual(settings.inbox, self.laptop.inbox)
        self.assertEqual(settings.state, self.laptop.state)
        self.assertEqual(settings.detection, "markers")
        self.assertIsNone(settings.problem)

    def test_missing_inbox_is_a_problem_not_a_crash(self):
        self.laptop.write_kit_config(inbox="")
        settings = self.laptop.kit.settings()
        self.assertIsNone(settings.state)
        self.assertIn("choose-folder", settings.problem)

    def test_missing_config(self):
        self.laptop.kit_config.unlink()
        self.assertIn("missing", self.laptop.kit.settings().problem)

    def test_detection_defaults_to_markers_like_the_kit(self):
        config = json.loads(self.laptop.kit_config.read_text())
        del config["detection"]
        self.laptop.kit_config.write_text(json.dumps(config))
        self.assertEqual(self.laptop.kit.settings().detection, "markers")


class Journal(unittest.TestCase):
    def setUp(self):
        self.laptop = Laptop()

    def tearDown(self):
        self.laptop.close()

    def test_no_journal_yet(self):
        self.assertEqual(self.laptop.kit.jobs(self.laptop.state), [])

    def test_reads_jobs_without_changing_the_journal(self):
        name = self.laptop.add_example_job()
        job = self.laptop.publish(name)
        journal = self.laptop.state / "jobs.sqlite3"
        before = (digest(journal), journal.stat().st_mtime_ns)
        rows = self.laptop.kit.jobs(self.laptop.state)
        self.assertEqual([(r["id"], r["folder"], r["stage"]) for r in rows], [(job, name, "READY")])
        self.assertEqual(self.laptop.kit.job(self.laptop.state, name)["id"], job)
        self.assertEqual(self.laptop.kit.job(self.laptop.state, job)["folder"], name)
        self.assertIsNone(self.laptop.kit.job(self.laptop.state, "other"))
        self.assertEqual((digest(journal), journal.stat().st_mtime_ns), before)

    def test_read_only_connection_cannot_write(self):
        self.laptop.journal().close()
        with self.assertRaises(Exception):
            self.laptop.kit._read(self.laptop.state, "INSERT INTO settings VALUES ('x','y')")

    def test_waiting_folders(self):
        with closing(self.laptop.journal()) as db:
            db.execute("INSERT INTO watched_folders VALUES ('new_job', 'abc', 1, 1)")
            db.execute("INSERT INTO watched_folders VALUES ('old_job', NULL, NULL, NULL)")
        self.assertEqual(self.laptop.kit.waiting_folders(self.laptop.state), ["new_job"])

    def test_never_takes_the_kit_lock(self):
        lock = self.laptop.state / "worker.lock"
        self.laptop.kit.jobs(self.laptop.state)
        Kit.watcher_state(self.laptop.state)
        self.assertFalse(lock.exists())

    def test_lock_probe_off_windows_is_unknown(self):
        self.assertEqual(Kit.watcher_state(self.laptop.state, os_name="posix"), "unknown")
        self.assertEqual(Kit.watcher_state(None), "unknown")

    def test_lock_probe_windows_paths_without_a_lock(self):
        # Only the "no lock held" paths can run off Windows.
        self.assertEqual(Kit.watcher_state(self.laptop.state, os_name="nt"), "stopped")
        (self.laptop.state / "worker.lock").write_bytes(b".")
        self.assertEqual(Kit.watcher_state(self.laptop.state, os_name="nt"), "stopped")

    def test_receipt(self):
        job = "0b8a2d4e-4b1c-4a7e-9c55-1f0d7d1a6b11"
        self.assertIsNone(Kit.receipt(self.laptop.state, job))
        self.assertIsNone(Kit.receipt(self.laptop.state, "../../etc"))
        self.laptop.write_receipt(job, "folder")
        self.assertEqual(Kit.receipt(self.laptop.state, job)["arc_path"], "/pcl_photonics/ebl/folder")


class MarkReady(unittest.TestCase):
    def setUp(self):
        self.laptop = Laptop()

    def tearDown(self):
        self.laptop.close()

    def test_marks_a_folder_the_kit_then_picks_up(self):
        name = self.laptop.add_example_job()
        marker, manifest = self.laptop.kit.mark_ready(name)
        self.assertEqual(marker, self.laptop.inbox / (name + ".ready.json"))
        self.assertEqual(len(manifest["inventory"]["files"]), 10)
        with closing(self.laptop.journal()) as db:
            self.assertEqual(self.laptop.at.discover(db, self.laptop.inbox), 0)
        self.assertEqual(self.laptop.kit.jobs(self.laptop.state)[0]["id"], manifest["job_id"])

    def test_same_folder_twice_returns_same_marker(self):
        name = self.laptop.add_example_job()
        first = self.laptop.kit.mark_ready(name)[1]["job_id"]
        self.assertEqual(self.laptop.kit.mark_ready(name)[1]["job_id"], first)

    def test_refuses_paths_and_odd_names(self):
        for bad in ["", ".", "..", "a/b", "a\\b", "C:job", "C:\\inbox\\job", "/tmp", "../x", "job\x00",
                    "job.", "job ", 5, None]:
            with self.subTest(bad=bad), self.assertRaises(KitProblem):
                self.laptop.kit.mark_ready(bad)

    def test_accepts_plain_names(self):
        self.assertEqual(check_folder_name(" 70nA_32SQ design (2) "), "70nA_32SQ design (2)")

    def test_refuses_missing_folder_file_and_link(self):
        with self.assertRaisesRegex(KitProblem, "No folder"):
            self.laptop.kit.mark_ready("nothing_here")
        (self.laptop.inbox / "a_file").write_text("x")
        with self.assertRaisesRegex(KitProblem, "not a folder"):
            self.laptop.kit.mark_ready("a_file")
        outside = self.laptop.tmp / "outside"
        outside.mkdir()
        (outside / "f.txt").write_text("x")
        os.symlink(outside, self.laptop.inbox / "link", target_is_directory=True)
        with self.assertRaisesRegex(KitProblem, "without links"):
            self.laptop.kit.mark_ready("link")
        self.assertFalse((self.laptop.inbox / "link.ready.json").exists())

    def test_refuses_in_folders_mode(self):
        self.laptop.write_kit_config(detection="folders")
        name = self.laptop.add_example_job()
        with self.assertRaisesRegex(KitProblem, "folders mode"):
            self.laptop.kit.mark_ready(name)
        self.assertFalse((self.laptop.inbox / (name + ".ready.json")).exists())

    def test_empty_folder_message(self):
        (self.laptop.inbox / "empty").mkdir()
        with self.assertRaisesRegex(KitProblem, "No data files"):
            self.laptop.kit.mark_ready("empty")


class AdapterConfig(unittest.TestCase):
    def setUp(self):
        self.laptop = Laptop()

    def tearDown(self):
        self.laptop.close()

    def write(self, data):
        path = self.laptop.tmp / "config.local.json"
        path.write_text(json.dumps(data))
        return path

    def base(self):
        return {"kit_folder": str(KIT), "hierarchy": {"organization": "ornl", "facility": "pcl",
                "system": "ebl", "service": "ebl-upload"}, "broker": {"host": "h", "username": "u"}}

    def test_defaults(self):
        config = load(self.write(self.base()))
        self.assertEqual(config.broker["protocol"], "mqtt5.0")
        self.assertEqual(config.password_env, "IHUB_BROKER_PASSWORD")
        self.assertEqual(config.kit_folder, KIT)

    def test_refuses_password_in_file(self):
        data = self.base()
        data["broker"]["password"] = "secret"
        with self.assertRaisesRegex(ConfigProblem, "environment variable"):
            load(self.write(data))

    def test_refuses_missing_names(self):
        data = self.base()
        del data["hierarchy"]["facility"]
        with self.assertRaisesRegex(ConfigProblem, "facility"):
            load(self.write(data))

    def test_example_config_loads(self):
        from helpers import ADAPTER
        config = load(ADAPTER / "config.example.json")
        # On the laptop the adapter folder sits inside the kit folder.
        self.assertEqual(config.kit_folder, ADAPTER.parent)
        self.assertFalse(config.broker.get("is_root"))


if __name__ == "__main__":
    unittest.main()
