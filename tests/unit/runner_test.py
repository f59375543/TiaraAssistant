import json
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path

from tiara.config import default_config
from tiara.runner import Runner


class FakeDevice:
    def __init__(self):
        self.cancel = None
        self.calls = []

    def size(self):
        return 1920, 1080

    def tap(self, x, y):
        self.calls.append(("tap", x, y))

    def swipe(self, x1, y1, x2, y2, duration_ms):
        self.calls.append(("swipe", x1, y1, x2, y2, duration_ms))

    def key(self, code):
        self.calls.append(("key", code))

    def launch_game(self):
        self.calls.append(("launch_game",))


class RunnerTest(unittest.TestCase):
    def make_runner(self, root, device=None, sleeps=None):
        config = default_config()
        sleeps = [] if sleeps is None else sleeps
        return Runner(
            config,
            root,
            device=device,
            sleep=lambda seconds: sleeps.append(seconds),
            now=lambda: datetime(2026, 12, 14, 12, 0),
        )

    def test_preview_observes_disabled_completed_and_attempted(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            runner = self.make_runner(root)
            runner.config["tasks"][3]["enabled"] = True
            day = date(2026, 12, 14)
            runner._mark_done("mail", day)
            runner._claim_attempt("guild_daily", day)
            preview = {row["id"]: row for row in runner.preview()}
            self.assertEqual(preview["dismiss_popups"]["status"], "disabled")
            self.assertEqual(preview["mail"]["status"], "completed")
            self.assertEqual(preview["guild_daily"]["status"], "attempted")
            self.assertEqual(preview["signin"]["status"], "pending")

    def test_preview_selected_tasks_and_unknown_id(self):
        with tempfile.TemporaryDirectory() as temporary:
            runner = self.make_runner(Path(temporary))
            selected = {row["id"]: row for row in runner.preview(["mail"])}
            self.assertEqual(selected["mail"]["status"], "pending")
            self.assertEqual(selected["signin"]["status"], "not_selected")
            with self.assertRaises(RuntimeError):
                runner.preview(["missing"])

    def test_step_interpreter_scales_input_and_runs_repeat(self):
        device = FakeDevice()
        sleeps = []
        with tempfile.TemporaryDirectory() as temporary:
            runner = self.make_runner(Path(temporary), device=device, sleeps=sleeps)
            runner._step({"type": "tap", "x": 0.5, "y": 0.5, "wait": 0.25})
            runner._step({"type": "swipe", "x1": 0.1, "y1": 0.2, "x2": 0.8, "y2": 0.9,
                          "duration_ms": 500, "wait": 0.1})
            runner._step({"type": "key", "code": 4})
            runner._step({"type": "repeat", "times": 2, "steps": [{"type": "sleep", "seconds": 0.05}]})
            self.assertEqual(device.calls, [
                ("tap", 960, 540),
                ("swipe", 192, 216, 1536, 972, 500),
                ("key", 4),
            ])
            self.assertEqual(sleeps, [0.25, 0.1, 0, 0.05, 0.05])

    def test_state_mark_attempt_prune_and_reset(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            runner = self.make_runner(root)
            day = date(2026, 12, 14)
            runner._mark_done("signin", day)
            self.assertFalse(runner._claim_attempt("signin", day))
            self.assertTrue(runner._claim_attempt("mail", day))
            self.assertFalse(runner._claim_attempt("mail", day))
            state = json.loads((root / "state.json").read_text(encoding="utf-8"))
            self.assertEqual(state["2026-12-14"], ["signin"])
            self.assertTrue((root / ".daily-attempts" / "2026-12-14" / "mail").is_file())

            old_folder = root / ".daily-attempts" / "2020-01-01"
            old_folder.mkdir(parents=True)
            (old_folder / "old_task").touch()
            runner._prune_attempts()
            self.assertFalse(old_folder.exists())

            self.assertEqual(runner.reset_today(), 2)
            self.assertNotIn("2026-12-14", json.loads((root / "state.json").read_text(encoding="utf-8")))
            self.assertFalse((root / ".daily-attempts" / "2026-12-14").exists())


if __name__ == "__main__":
    unittest.main()
