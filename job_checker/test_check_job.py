"""Tests for check_job. Run: python -m unittest discover job_checker"""

import shutil
import tempfile
import unittest
from pathlib import Path

from check_job import check_job

EXAMPLE = Path(__file__).resolve().parent.parent / "example_data" / "70nA_32SQ_design_20250205"
SDF = "SQ32_LSElectrode_4in_400nm_70nA.sdf"
JDF = "SQ32_LSElectrode_4in_400nm_70nA.jdf"


class CheckJobTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.job = self.tmp / "job"
        shutil.copytree(EXAMPLE, self.job)

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def edit(self, name, old, new):
        path = self.job / name
        text = path.read_text()
        self.assertIn(old, text)
        path.write_text(text.replace(old, new))

    def errors(self, folder=None):
        return [f.message for f in check_job(folder or self.job).errors]

    def assert_error(self, fragment, folder=None):
        errors = self.errors(folder)
        self.assertTrue(any(fragment in e for e in errors), f"no error with {fragment!r} in {errors}")

    def test_example_job_passes(self):
        report = check_job(EXAMPLE)
        self.assertEqual([f.text() for f in report.findings], [])

    def test_space_in_folder_name(self):
        spaced = self.tmp / "my job"
        self.job.rename(spaced)
        self.assert_error("space", spaced)

    def test_missing_v30(self):
        (self.job / "EBL_Marker_set.v30").unlink()
        self.assert_error("'EBL_Marker_set.v30' is not in the job folder")

    def test_v30_case_mismatch(self):
        self.edit(JDF, "'EBL_Marker_set.v30'", "'ebl_marker_set.v30'")
        self.assert_error("Case matters")

    def test_missing_jdi_is_warning_only(self):
        (self.job / "EBL_Marker_set.jdi").unlink()
        report = check_job(self.job)
        self.assertEqual(report.errors, [])
        self.assertEqual(len(report.findings), 1)

    def test_missing_jdf(self):
        (self.job / JDF).unlink()
        self.assert_error("No JDF file")

    def test_sdf_layer_not_in_jdf(self):
        self.edit(SDF, "70nA',2", "70nA',3")
        self.assert_error("Layer 3 is not in")

    def test_bad_path_name(self):
        self.edit(JDF, "MASK00", "MASK09")
        self.assert_error("not in calib.men")

    def test_unknown_condition_file(self):
        self.edit(JDF, "'70nA_Ap6'", "'75nA_Ap6'")
        self.assert_error("not in the VT list")

    def test_wrong_eos_mode(self):
        self.edit(JDF, "EOS 8,", "EOS 10,")
        self.assert_error("EOS 10 does not go with")

    def test_stdcur_mismatch(self):
        self.edit(JDF, "STDCUR 70", "STDCUR 50")
        self.assert_error("STDCUR 50 does not match")

    def test_objapt_mismatch(self):
        self.edit(JDF, "OBJAPT 6", "OBJAPT 8")
        self.assert_error("OBJAPT 8 does not match")

    def test_multi_current_needs_mask05_or_06(self):
        text = (self.job / JDF).read_text()
        head, tail = text.split("LAYER    2")
        tail = tail.replace("'70nA_Ap6'", "'10nA_Ap6'").replace("STDCUR 70", "STDCUR 10")
        (self.job / JDF).write_text(head + "LAYER    2" + tail)
        self.assert_error("PATH must be MASK05 or MASK06")
        self.edit(JDF, "MASK00", "MASK05")
        self.assertEqual(self.errors(), [])

    def test_mixed_kv(self):
        text = (self.job / JDF).read_text()
        head, tail = text.split("LAYER    2")
        tail = tail.replace("EOS 8, '70nA_Ap6'", "EOS 3, '50nA_Ap8'").replace("STDCUR 70", "STDCUR 50").replace("OBJAPT 6", "OBJAPT 8")
        (self.job / JDF).write_text(head + "LAYER    2" + tail)
        self.assert_error("mixes 100 kV and 200 kV")

    def test_ffocus_with_chipal_1(self):
        self.edit(JDF, "PATH    MASK00", "CHIPAL 1\nFFOCUS\nPATH    MASK00")
        self.assert_error("fails the schd compile")

    def test_ffocus_with_chipal_0_is_fine(self):
        self.edit(JDF, "PATH    MASK00", "CHIPAL 0\nFFOCUS\nPATH    MASK00")
        self.assertEqual(self.errors(), [])

    def test_assign_of_undefined_pattern(self):
        self.edit(JDF, "ASSIGN P(2)", "ASSIGN P(7)")
        self.assert_error("ASSIGN uses P(7)")


if __name__ == "__main__":
    unittest.main()
