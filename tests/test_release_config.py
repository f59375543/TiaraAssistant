import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from hka.config import ConfigError, load_config, save_config, task_presets, validate_config
from hka.defaults import (DEFAULT_CONFIG, DEFAULT_LAUNCH_STEPS, LAUNCH_WAIT, LEGACY_LAUNCH_STEPS,
                          LEGACY_POPUP_STEPS)
from hka.web import WebState, config_revision, config_snapshot, save_config_snapshot


class ReleaseConfigTests(unittest.TestCase):
    def test_file_and_web_accept_utf8_bom_and_report_bad_encoding(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "synthetic.json"
            path.write_text(json.dumps(DEFAULT_CONFIG), encoding="utf-8-sig")
            loaded = load_config(path)
            snapshot = config_snapshot(path)
            self.assertEqual(snapshot["tasks"], loaded["tasks"])
            self.assertEqual(snapshot["_revision"], config_revision(path))
            path.write_bytes(bytes([255, 0, 253]))
            for reader in (load_config, config_snapshot):
                with self.subTest(reader=reader.__name__), self.assertRaisesRegex(ConfigError, "UTF-8"):
                    reader(path)
            self.assertTrue(any("UTF-8" in message for message in WebState(path).logs))

    def test_invalid_enum_objects_raise_config_error_with_field(self):
        cases = [
            ({"type": []}, "type"),
            ({"type": "game_flow", "flow": {}}, "flow"),
            ({"type": "wait_image", "image": "a.png", "on_missing": []}, "on_missing"),
            ({"type": "game_flow", "flow": "quick_battle", "options": {"stage": {}}}, "stage"),
            ({"type": "game_flow", "flow": "stamina_farm",
              "options": {"combat": {"mode": []}}}, "combat.mode"),
            ({"type": "game_flow", "flow": "stamina_farm",
              "options": {"combat": {"weapons": {"A": {"mode": []}}}}}, "按键模式"),
        ]
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        for step, field in cases:
            cfg["tasks"][0]["steps"] = [step]
            with self.subTest(field=field), self.assertRaisesRegex(ConfigError, field):
                validate_config(cfg)
        cfg["tasks"][0]["schedule"] = {"type": []}
        with self.assertRaisesRegex(ConfigError, "schedule.type"):
            validate_config(cfg)

    def test_removed_settings_are_ignored_and_not_saved(self):
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        # Values that the removed features used to reject or act on.
        cfg["notifications"] = {"on_success": "false", "email": {"enabled": "false"},
                                "webhooks": [{"url": "https://example.test/mock"}]}
        cfg["runtime"].update(scheduler_enabled=True, daily_at="not a time", retry_attempts="9")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            path.write_text(json.dumps(cfg), encoding="utf-8")
            snapshot = config_snapshot(path)
            self.assertNotIn("notifications", snapshot)
            self.assertNotIn("scheduler_enabled", snapshot["runtime"])
            self.assertNotIn("daily_at", snapshot["runtime"])
            snapshot["tasks"][0]["name"] = "改名测试"
            save_config_snapshot(path, snapshot)
            saved = json.loads(path.read_text(encoding="utf-8"))
            self.assertNotIn("notifications", saved)
            self.assertNotIn("notifications", load_config(path))
            self.assertEqual(saved["tasks"][0]["name"], "改名测试")

    def test_stock_launch_wait_migrates_but_a_custom_wait_is_kept(self):
        source = copy.deepcopy(DEFAULT_CONFIG)
        launch = next(t for t in source["tasks"] if t["id"] == "launch")
        self.assertEqual(launch["steps"], DEFAULT_LAUNCH_STEPS)
        self.assertEqual(launch["steps"][0]["wait"], LAUNCH_WAIT)
        self.assertEqual(next(t for t in task_presets() if t["id"] == "launch")["steps"][0]["wait"], LAUNCH_WAIT)
        launch["steps"] = copy.deepcopy(LEGACY_LAUNCH_STEPS)
        launch.pop("required")
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "config.json"
            def loaded():
                path.write_text(json.dumps(source), encoding="utf-8")
                return next(t for t in load_config(path)["tasks"] if t["id"] == "launch")
            task = loaded()
            self.assertEqual(task["steps"], DEFAULT_LAUNCH_STEPS)
            self.assertTrue(task["required"])
            launch["steps"][0]["wait"] = 10
            task = loaded()
            self.assertEqual(task["steps"][0]["wait"], 10)
            self.assertNotIn("required", task)

    def test_legacy_popup_migration_only_without_customizations(self):
        source = copy.deepcopy(DEFAULT_CONFIG)
        task = next(t for t in source["tasks"] if t["id"] == "dismiss_popups")
        task["steps"] = copy.deepcopy(LEGACY_POPUP_STEPS)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            path = root / "config.json"
            def loaded_steps():
                path.write_text(json.dumps(source), encoding="utf-8")
                return next(t for t in load_config(path)["tasks"] if t["id"] == "dismiss_popups")["steps"]
            self.assertEqual(loaded_steps(), [{"type": "game_flow", "flow": "dismiss_login_popups"}])
            templates = root / "templates"
            templates.mkdir()
            marker = templates / "popup_close.png"
            marker.touch()
            self.assertEqual(loaded_steps(), LEGACY_POPUP_STEPS)
            marker.unlink()
            task["steps"][0]["times"] = 3
            self.assertEqual(loaded_steps(), task["steps"])

    def test_load_wait_and_flags_must_be_valid_before_execution(self):
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        step = next(t for t in cfg["tasks"] if t["id"] == "stamina_farm")["steps"][0]
        for value in (None, "10", True, float("nan"), float("inf"), -1):
            with self.subTest(value=value), self.assertRaisesRegex(ConfigError, "load_wait"):
                step["options"]["load_wait"] = value
                validate_config(cfg)
        step["options"]["load_wait"] = 0.5
        validate_config(cfg)
        for section, key in (("emulator", "stop_after_run"), ("runtime", "stop_on_error"),
                             ("runtime", "ocr_legacy_upscale")):
            candidate = copy.deepcopy(cfg)
            candidate[section][key] = "false"
            with self.assertRaisesRegex(ConfigError, key):
                validate_config(candidate)

    def test_break_only_inside_repeat_including_conditional_branches(self):
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        early_exit = {"type": "tap_image", "image": "x.png", "on_missing": "break_repeat"}
        branch = {"type": "if_image", "image": "y.png", "then": [early_exit]}
        cfg["tasks"][0]["steps"] = [branch]
        with self.assertRaisesRegex(ConfigError, "break_repeat"):
            validate_config(cfg)
        cfg["tasks"][0]["steps"] = [{"type": "repeat", "times": 2, "steps": [branch]}]
        validate_config(cfg)
