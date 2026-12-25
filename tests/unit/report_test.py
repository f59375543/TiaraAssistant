import json
import tempfile
import unittest
from pathlib import Path

from tiara.runner import load_latest_report


class ReportTest(unittest.TestCase):
    def test_latest_well_formed_report_is_selected(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            valid = {
                "status": "success",
                "finished_at": "2026-12-14T12:00:00",
                "tasks": [{"id": "signin", "status": "success"}],
                "not_run": [],
            }
            (root / "run_20261214_120000.json").write_text(
                json.dumps(valid), encoding="utf-8"
            )
            (root / "run_20261214_120001.json").write_text("{broken", encoding="utf-8")
            self.assertEqual(load_latest_report(root)["status"], "success")

    def test_invalid_or_unknown_status_reports_are_ignored(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for name, status in (("run_1.json", "running"), ("run_2.json", "nothing_to_do")):
                (root / name).write_text(json.dumps({
                    "status": status,
                    "finished_at": "2026-12-14T12:00:00",
                    "tasks": [],
                    "not_run": [],
                }), encoding="utf-8")
            self.assertIsNone(load_latest_report(root))


if __name__ == "__main__":
    unittest.main()
