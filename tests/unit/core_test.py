import io
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from PIL import Image

from tiara.config import default_config
from tiara.core.clock import execution_day
from tiara.core.events import Event
from tiara.core.models import TaskPlan
from tiara.execution.logging import RunLog
from tiara.execution.reports import read_json, task_rows, validate_status
from tiara.recognition.frame import Frame
from tiara.recognition.geometry import crop_region, scale_logical_point, scale_ratio_point


class CoreTest(unittest.TestCase):
    def test_clock_models_and_event_are_structured(self):
        before = datetime(2026, 12, 14, 3, 59)
        boundary = datetime(2026, 12, 14, 4, 0)
        self.assertEqual(execution_day({"daily_reset_at": "04:00"}, before).isoformat(), "2026-12-13")
        self.assertEqual(execution_day({"daily_reset_at": "04:00"}, boundary).isoformat(), "2026-12-14")
        task = TaskPlan.from_config(0, default_config()["tasks"][0])
        self.assertEqual(task.task_id, "launch")
        event = Event("run-1", "task_started", boundary, task_id=task.task_id, task_index=0)
        self.assertEqual(event.as_dict()["run_id"], "run-1")
        self.assertEqual(event.as_dict()["task_id"], "launch")

    def test_frame_geometry_and_report_helpers(self):
        image = Image.new("RGB", (20, 10), (30, 30, 30))
        output = io.BytesIO()
        image.save(output, format="PNG")
        frame = Frame(output.getvalue())
        part, left, top = crop_region(frame.pixels, (0.25, 0.2, 0.75, 0.8), 20, 10)
        self.assertEqual((left, top, part.shape[:2]), (5, 2, (6, 10)))
        self.assertEqual(scale_logical_point(800, 450, 1920, 1080), (960, 540))
        self.assertEqual(scale_ratio_point(0.5, 0.5, 1920, 1080), (960, 540))
        self.assertEqual(validate_status("nothing_to_do"), "nothing_to_do")
        with tempfile.TemporaryDirectory() as temporary:
            run_dir = Path(temporary) / "run-1"
            path = run_dir / "run.json"
            RunLog(run_dir, "run-1").write_run({
                "tasks": [{"task_index": 0, "task_id": "launch"}],
                "not_run": [{"task_index": 1, "task_id": "signin"}],
            })
            run = {"tasks": [{"task_index": 1, "task_id": "signin"}],
                   "not_run": [{"task_index": 0, "task_id": "launch"}]}
            self.assertEqual([row["task_id"] for row in task_rows(run)], ["launch", "signin"])
            self.assertTrue(path.parent.exists())
            self.assertEqual(read_json(path)["tasks"][0]["task_id"], "launch")


if __name__ == "__main__":
    unittest.main()
