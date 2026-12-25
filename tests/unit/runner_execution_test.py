import copy
import json
import os
import runpy
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from tiara.config import default_config, load_config
from tiara.core.errors import EquipmentFull, NavigationError, SkipTask
from tiara.device.adb import AdbTransportError
from tiara.execution.runner import ExecutionRunner
from tiara.recognition.ocr import Hit
from tiara.runner import load_latest_report
from tiara.tasks.expeditions import Expeditions


validate_report = runpy.run_path(str(Path(__file__).resolve().parents[2] / "tools/validate_reports.py"))["validate"]


def fixture_config():
    path = Path(os.environ.get("TIARA_CONFIG_FIXTURE", "config.json"))
    if path.is_file() or "TIARA_CONFIG_FIXTURE" in os.environ:
        cfg = load_config(path)
    else:
        cfg = default_config()
        extra = copy.deepcopy(cfg["tasks"][14])
        extra["id"] += "_2"
        cfg["tasks"].insert(16, extra)
        for i, limit in ((10, 30), (14, 0), (16, 0)):
            options = cfg["tasks"][i]["steps"][0]["options"]
            options.update(max_runs=limit, first_clear="auto" if i == 10 else False)
            options["combat"].update(mode="buttons", max_cycles=30)
    cfg["runtime"].update(run_dir="logs", stop_on_error=False)
    for task in cfg["tasks"]:
        task.update(schedule={"type": "daily"}, enabled=task["id"] != "festival_event")
    return cfg


class Device:
    package = "offline"
    serial = "fixture"
    emulator_path = ""

    def __init__(self):
        self.calls = []

    def connect(self):
        self.calls.append("connect")

    def installed(self):
        return True

    def size(self):
        return (1920, 1080)

    def screen(self):
        self.calls.append("screen")
        return b"mock screenshot"

    def launch_game(self):
        self.calls.append("launch_game")

    def tap(self, x, y):
        self.calls.append((x, y))


def export(key, directory, defect=None):
    if key not in os.environ:
        return
    target = Path(os.environ[key]).resolve()
    target.mkdir(parents=True, exist_ok=False)
    if defect == "empty":
        return
    for name in ("run.json", "events.jsonl", "metrics.json"):
        text = (directory / name).read_text(encoding="utf-8").replace(directory.name, target.name)
        if defect == "corrupt" and name == "run.json":
            text = "{broken"
        if defect == "missing" and name == "events.jsonl":
            continue
        if defect == "interrupted":
            if name == "run.json":
                data = json.loads(text)
                data.update(status="running", finished_at=None, tasks=[], not_run=[])
                text = json.dumps(data)
            elif name == "events.jsonl":
                lines = text.splitlines()
                last = next(i for i, s in enumerate(lines) if json.loads(s)["event"] == "step_started")
                text = "\n".join(lines[:last + 1]) + "\n"
            else:
                text = "{}"
        (target / name).write_text(text, encoding="utf-8")


class ExecutionRunnerTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.cfg = fixture_config()
        self.events = []
        self.now = datetime(2026, 12, 14, 12, 0)
        self.device = Device()
        self.runner = ExecutionRunner(self.cfg, self.base, device=self.device, entrypoint="-o",
                                      log=lambda _: None, sleep=lambda _: None, now=lambda: self.now,
                                      on_event=self.events.append)

    def test_success_and_nothing_to_do_samples(self):
        with patch("tiara.tasks.flows.run_flow", return_value=None):
            result = self.runner.run()
        self.assertEqual(result["status"], "success")
        self.assertEqual(len(result["tasks"]), 17)
        self.assertEqual(result["tasks"][0]["details"]["steps"]["completed"], 2)
        self.assertEqual(result["tasks"][14]["precondition"]["statuses"]["presence"], "success")
        self.assertEqual(result["metrics"]["actions"], 1)
        self.assertEqual(load_latest_report(self.runner.run_dir)["run_id"], result["run_id"])
        directory = self.runner.run_dir / "runs" / result["run_id"]
        export("TIARA_TEST_RUN", directory)
        for key, defect in (("EMPTY", "empty"), ("MISSING_EVENTS", "missing"),
                            ("CORRUPT", "corrupt"), ("INTERRUPTED", "interrupted")):
            export(f"TIARA_TEST_{key}_RUN", directory, defect)
        self.events.clear()
        for task in self.cfg["tasks"]:
            task["enabled"] = False
        result = self.runner.run()
        self.assertEqual(result["status"], "nothing_to_do")
        self.assertEqual(len(result["not_run"]), 18)
        self.assertEqual([e["event"] for e in self.events], ["run_started", "run_finished"])
        export("TIARA_TEST_NOTHING_TO_DO_RUN", self.runner.run_dir / "runs" / result["run_id"])

    def test_no_overwriting_evidence(self):
        with patch.dict(os.environ, {"TIARA_TEST_RUN": str(self.base)}):
            with self.assertRaises(FileExistsError):
                export("TIARA_TEST_RUN", self.base)

    def test_reset_restores_the_full_plan_and_keeps_diagnostic_logs(self):
        runner = self.runner
        initial = runner.preview()
        with patch("tiara.tasks.flows.run_flow", return_value=None):
            first = runner.run()
            self.assertNotEqual(runner.preview(), initial)
            runner.reset_today()
            self.assertEqual(runner.preview(), initial)
            self.assertIsNone(load_latest_report(runner.run_dir))
            self.assertIsNone(validate_report(runner.run_dir / "runs" / first["run_id"], 0))
            second = runner.run()
        self.assertEqual(second["status"], "success")
        self.assertEqual([r["id"] for r in second["tasks"]], [r["id"] for r in initial if r["status"] == "pending"])
        self.assertEqual(load_latest_report(runner.run_dir)["run_id"], second["run_id"])

    def test_reset_respects_task_day_and_rolls_back_if_state_write_fails(self):
        runner = self.runner
        self.cfg["runtime"]["daily_reset_at"] = "04:00"
        previous = self.now.replace(day=13).date()
        runner._mark_done("signin", previous)
        runner._mark_done("mail", runner.today)
        runner._claim_attempt("guild_daily", runner.today)
        runner.run_dir.mkdir()
        before, after = (runner.run_dir / f"run_{i}.json" for i in range(2))
        for path, stamp in ((before, "03:59:59"), (after, "04:00:00")):
            path.write_text(json.dumps(dict(status="success", started_at=f"2026-12-14T{stamp}",
                                            finished_at="2026-12-14T04:01:00", tasks=[])), encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "任务日已变化"):
            runner.reset_today(expected_day=str(previous))
        with patch("tiara.execution.state.write_json", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                runner.reset_today()
        self.assertTrue(after.exists())
        self.assertTrue(runner._attempt_path("guild_daily", runner.today).exists())
        self.assertEqual(runner.reset_today(), 2)
        self.assertEqual(runner._load_state(), {str(previous): ["signin"]})
        self.assertTrue(before.exists())
        self.assertFalse(after.exists())

    def test_cancel_and_nested_context(self):
        self.cfg["tasks"][0]["steps"] = [{"type": "repeat", "times": 2, "steps": [
            {"type": "tap", "x": 0.5, "y": 0.5}]}]
        self.runner._sleep = lambda _: self.runner.cancel.set()
        result = self.runner.run()
        self.assertEqual((result["status"], len(result["not_run"])), ("cancelled", 17))
        self.assertEqual(result["tasks"][0]["last_step"]["step_path"], [0, "steps", 0, 0])
        self.assertEqual(self.device.calls, ["connect", (960, 540)])
        self.assertEqual([e["step_index"] for e in self.events if e["event"] == "action_submitted"], [0])
        self.assertIsNone(validate_report(self.runner.run_dir / "runs" / result["run_id"], 1))

    def test_cross_day_claims_new_attempt_without_repeating_input(self):
        self.now = datetime(2026, 12, 14, 3, 59)
        self.cfg["runtime"]["daily_reset_at"] = "04:00"
        self.cfg["tasks"][0]["frequency"] = "once_per_day"
        self.device.launch_game = lambda: setattr(self, "now", self.now.replace(hour=4))
        result = self.runner.run()
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["tasks"][0]["details"]["day_change"]["finished_day"], "2026-12-14")
        self.assertEqual(len(list((self.base / ".daily-attempts").glob("*/launch"))), 2)
        self.assertEqual(self.runner.preview()[0]["status"], "attempted")
        self.assertEqual(result["not_run"][0]["status"], "stopped_after_error")

    def test_only_one_navigation_recovery_then_independent_steps(self):
        self.cfg["tasks"][3]["steps"] = [{"type": "sleep", "seconds": 0}]
        with patch("tiara.tasks.flows.run_flow", side_effect=NavigationError("lost")), \
                patch("tiara.tasks.navigation.Navigation._home", side_effect=NavigationError("lost")) as recover:
            result = self.runner.run(task_ids=["signin", "dismiss_popups", "mail"])
        recover.assert_called_once()
        self.assertEqual([r["status"] for r in result["tasks"]], ["failed", "success"])
        self.assertEqual([e["event"] for e in self.events if e["event"].startswith("recovery")],
                         ["recovery_started", "recovery_finished"])

    def test_equipment_full_stops_and_preserves_decision_frame(self):
        def full(runner, step):
            runner.last_decision_frame = b"evidence"
            raise EquipmentFull()
        with patch("tiara.tasks.flows.run_flow", side_effect=full):
            result = self.runner.run(task_ids=["signin", "mail"])
        self.assertEqual(result["attention_required"]["code"], "equipment_full")
        root = self.runner.run_dir / "runs" / result["run_id"]
        legacy = load_latest_report(self.runner.run_dir)
        for path, report in ((self.runner.run_dir, legacy), (root, json.loads((root / "run.json").read_bytes()))):
            with self.subTest(path=path.name):
                screenshot = report["tasks"][0]["screenshot"]
                self.assertEqual(report["attention_required"]["screenshot"], screenshot)
                self.assertEqual(report["artifacts"], [screenshot])
                self.assertEqual((path / screenshot).read_bytes(), b"evidence")
        self.assertEqual(self.device.calls, ["connect"])
        self.assertEqual(len(result["tasks"]), 1)
        self.assertIsNone(validate_report(root, 1))
        (root / result["artifacts"][0]).unlink()
        self.assertIsNotNone(validate_report(root, 1))

    def test_screenshot_write_error_invalidates_evidence_only(self):
        for index, status, exit_code in ((1, "failed", 1), (3, "skipped", 0)):
            with self.subTest(status=status):
                task = self.cfg["tasks"][index]
                if status == "failed":
                    task["steps"] = [dict(type="wait_image", image="missing.png")]
                with patch("tiara.tasks.flows.run_flow", side_effect=SkipTask("skip", b"frame")), \
                        patch.object(Path, "write_bytes", side_effect=OSError("disk full")):
                    result = self.runner.run(task_ids=[task["id"]])
                root = self.runner.run_dir / "runs" / result["run_id"]
                self.assertEqual(result["tasks"][0]["status"], status)
                self.assertEqual(result["status"], "failed" if exit_code else "success")
                self.assertFalse(result["artifacts"])
                self.assertTrue(result["log_errors"])
                self.assertIn("disk full", result["log_errors"][0])
                errors = (self.runner.run_dir / "error.log").read_text(encoding="utf-8")
                self.assertIn(result["run_id"], errors)
                self.assertIn(".png", errors)
                self.assertIn("日志写入", validate_report(root, exit_code))

    def test_expedition_screenshots_resolve_in_both_reports(self):
        def unconfirmed(runner, step):
            game = Expeditions(runner)
            button = Hit("test", 1, 100, 200, 20, 10)
            def team(*args):
                runner.last_decision_frame = b"team"
                return button
            with patch.object(game, "_click"), patch.object(game, "_text", side_effect=team), \
                    patch.object(game, "_screen", return_value=b"screen"), patch.object(game, "_hits", return_value=[]), \
                    patch.object(game, "_dispatch_count", return_value=None):
                game._dispatch_team(b"list", None, button, (1, 5))
        with patch("tiara.tasks.flows.run_flow", side_effect=unconfirmed):
            result = self.runner.run(task_ids=["expeditions"])
        root = self.runner.run_dir / "runs" / result["run_id"]
        self.assertEqual(result["status"], "failed")
        self.assertEqual(len(result["artifacts"]), 3)
        self.assertIsNone(validate_report(root, 1))
        for report in (root / "run.json", next(self.runner.run_dir.glob("run_*.json"))):
            row = json.loads(report.read_bytes())["tasks"][0]
            self.assertEqual(row["details"], row["result"])
            evidence = row["details"]["expedition_dispatch"]
            for name in ("list", "team"):
                self.assertEqual((report.parent / evidence[name + "_screenshot"]).read_bytes(), name.encode())

    def test_selected_report_cannot_renumber_mail(self):
        with patch("tiara.tasks.flows.run_flow", return_value=None):
            result = self.runner.run(task_ids=["mail"])
        root = self.runner.run_dir / "runs" / result["run_id"]
        self.assertIsNone(validate_report(root, 0))
        result.update(planned_task_ids=["mail"], not_run=[])
        result["tasks"][0]["task_index"] = 0
        for event in self.events:
            if event.get("task_id") == "mail":
                event["task_index"] = 0
        (root / "run.json").write_text(json.dumps(result), encoding="utf-8")
        (root / "events.jsonl").write_text("".join(json.dumps(e) + "\n" for e in self.events), encoding="utf-8")
        self.assertIsNotNone(validate_report(root, 0))

    def test_validate_step_and_action_identity(self):
        with patch("tiara.tasks.flows.run_flow", side_effect=lambda runner, step: runner.tap(100, 200)):
            result = self.runner.run(task_ids=["stamina_farm"])
        root = self.runner.run_dir / "runs" / result["run_id"]
        self.assertIsNone(validate_report(root, 0))
        for name, change in (
            ("step_started", {"step_type": "sleep"}),
            ("step_started", {"flow": "mail"}),
            ("action_submitted", {"flow": "mail"}),
            ("action_submitted", {"step_type": "swipe"}),
            ("action_submitted", {"action": {"kind": "tap"}}),
            ("action_submitted", {"action": {"kind": "tap", "arguments": [1]}}),
            ("action_submitted", {"action": {"kind": "tap", "arguments": [True, 5]}}),
        ):
            with self.subTest(event=name, change=change):
                events = copy.deepcopy(self.events)
                next(e for e in events if e["event"] == name).update(change)
                (root / "events.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")
                self.assertIsNotNone(validate_report(root, 0))

    def test_log_failure_does_not_change_task(self):
        self.cfg["tasks"][1]["steps"] = [{"type": "sleep", "seconds": 0}]
        with patch("tiara.execution.logging.write_json", side_effect=OSError("disk full")):
            result = self.runner.run(task_ids=["signin"])
        self.assertEqual(result["status"], "success")
        self.assertTrue(result["log_errors"])
        self.assertIn("signin", self.runner._load_state()["2026-12-14"])

    def test_setup_failure_records_all_unstarted_tasks(self):
        self.device.connect = lambda: (_ for _ in ()).throw(AdbTransportError("offline"))
        result = self.runner.run()
        self.assertEqual(result["status"], "failed")
        self.assertEqual(len(result["not_run"]), 18)
        self.assertFalse(result["tasks"])
        self.assertFalse((self.base / ".daily-attempts").exists())
