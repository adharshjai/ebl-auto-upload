import shutil
import tempfile
import unittest
from pathlib import Path

from ebl_ihub import ebl_files
from ebl_ihub.ebl_files import job_details, parse_v30_header

from helpers import EXAMPLE


class ExampleJob(unittest.TestCase):
    def test_reads_example_job(self):
        found = job_details(EXAMPLE)
        jdf = found["jdf"][0]
        self.assertEqual(jdf["job_name"], "SQ32_LSEL")
        self.assertEqual(jdf["wafer_inch"], 4)
        self.assertEqual([layer["layer"] for layer in jdf["layers"]], [1, 2])
        first, second = jdf["layers"]
        self.assertEqual(first, {"layer": 1, "pattern_file": "SQ32_400nm_pitch.v30", "shot_pitch": 1600,
                                 "dose_setting": "90,1000,A", "area_dose_uc_cm2": 90,
                                 "eos_mode": 8, "eos_file": "70nA_Ap6",
                                 "beam_current_na": 70, "objective_aperture": 6})
        self.assertEqual(second["shot_pitch"], 400)
        self.assertEqual(second["dose_setting"], "1000,1000,A")
        self.assertEqual(second["area_dose_uc_cm2"], 1000)
        self.assertEqual(found["machine_types"], ["JBX-8100FS"])
        self.assertEqual(found["eos_descriptions"], ["200kV, 4th lens, 70nA, 130um Ap, 100nm, HT"])
        self.assertEqual(found["beamer_versions"], ["BEAMER Revision Number 7.1.0 (84289), Feb 26 2024"])
        patterns = {p["file"]: p for p in found["patterns"]}
        self.assertEqual(patterns["EBL_Marker_set.v30"],
                         {"file": "EBL_Marker_set.v30", "pattern_id": "EBL_MARKER_SET",
                          "format": "JEOL52 V3.0", "created_local": "2025-02-05T13:00:06"})
        self.assertEqual(patterns["SQ32_400nm_pitch.v30"]["created_local"], "2025-12-19T15:53:49")

    def test_no_file_contents_leak(self):
        text = repr(job_details(EXAMPLE))
        self.assertNotIn("PYTHONNODE_SCRIPT", text)
        self.assertNotIn("MODULAT", text)


class Robustness(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_missing_folder(self):
        self.assertEqual(job_details(self.dir / "nope"), {})

    def test_garbage_files(self):
        (self.dir / "a.v30").write_bytes(b"\x00\xff" * 100)
        (self.dir / "b.v30").write_bytes(b"ID")
        (self.dir / "c.jdf").write_bytes(b"\xff\xfe binary \x00 LAYER x\n")
        (self.dir / "d.Jobdeck").write_text("<m_EOS><m_Description>", encoding="utf-8")
        (self.dir / "e.jdi").write_text("", encoding="utf-8")
        found = job_details(self.dir)
        self.assertNotIn("patterns", found)
        self.assertEqual(found["jdf"][0]["layers"], [])

    def test_bad_v30_date(self):
        self.assertIsNone(parse_v30_header(b"IDX                       JEOL52V3.0\x00\x0099-99-2515:53:49"))

    def test_large_file_is_capped(self):
        old = ebl_files.MAX_TEXT
        ebl_files.MAX_TEXT = 64
        try:
            (self.dir / "big.ftxt").write_text("x" * 200 + "\nPROGRAM_VERSION late\n", encoding="utf-8")
            self.assertNotIn("beamer_versions", job_details(self.dir))
        finally:
            ebl_files.MAX_TEXT = old

    def test_internal_error_never_raises(self):
        old = ebl_files._job_details
        ebl_files._job_details = lambda folder: 1 / 0
        try:
            self.assertEqual(job_details(EXAMPLE), {})
        finally:
            ebl_files._job_details = old


if __name__ == "__main__":
    unittest.main()
