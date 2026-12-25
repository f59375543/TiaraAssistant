import copy
import json
import os
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path

from tiara.config import (
    ConfigError,
    LEGACY_LAUNCH_STEPS,
    default_config,
    execution_day,
    load_config,
    normalize,
    save_config,
    schedule_matches,
    validate,
)


EXPECTED_TASK_IDS = [
    "launch",
    "signin",
    "dismiss_popups",
    "mail",
    "guild_daily",
    "resonance_refresh",
    "free_gift",
    "familiar_love",
    "axis_garden",
    "expeditions",
    "stamina_farm",
    "bonus_double_stamina",
    "presence",
    "weekly_rewards",
    "stamina_farm_after_presence",
    "daily_rewards",
    "festival_event",
]

CONFIG_TASK_IDS = EXPECTED_TASK_IDS[:-1] + [
    "stamina_farm_after_presence_2",
    "festival_event",
]


class ConfigTest(unittest.TestCase):
    def test_default_config_has_baseline_tasks_and_reset(self):
        config = default_config()
        self.assertEqual(config["version"], 1)
        self.assertEqual([task["id"] for task in config["tasks"]], EXPECTED_TASK_IDS)
        self.assertEqual(config["runtime"]["daily_reset_at"], "04:00")
        self.assertEqual(config["tasks"][0]["steps"][0]["wait"], 5)

    def test_existing_user_config_has_the_full_task_order(self):
        fixture = Path(os.environ.get("TIARA_CONFIG_FIXTURE", Path.cwd() / "config.json"))
        if not fixture.is_file() and not os.environ.get("TIARA_CONFIG_FIXTURE"):
            self.skipTest("需要 v1 配置快照")
        loaded = load_config(fixture)
        self.assertEqual([task["id"] for task in loaded["tasks"]], CONFIG_TASK_IDS)

    def test_normalize_missing_reset_uses_midnight(self):
        config = copy.deepcopy(default_config())
        config["runtime"].pop("daily_reset_at")
        self.assertEqual(normalize(config)["runtime"]["daily_reset_at"], "00:00")

    def test_normalize_preserves_explicit_reset_and_migrates_legacy_launch(self):
        config = copy.deepcopy(default_config())
        config["runtime"]["daily_reset_at"] = "03:30"
        config["tasks"][0]["steps"] = copy.deepcopy(LEGACY_LAUNCH_STEPS)
        normalized = normalize(config)
        self.assertEqual(normalized["runtime"]["daily_reset_at"], "03:30")
        self.assertEqual(normalized["tasks"][0]["steps"][0]["wait"], 5)
        self.assertTrue(normalized["tasks"][0]["required"])

    def test_save_and_load_use_current_schema(self):
        config = default_config()
        config["notifications"] = {"enabled": True}
        config["scheduler_enabled"] = True
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.json"
            save_config(path, config)
            raw = json.loads(path.read_text(encoding="utf-8"))
            self.assertNotIn("notifications", raw)
            self.assertNotIn("scheduler_enabled", raw)
            self.assertEqual(load_config(path)["version"], 1)

    def test_schedule_variants(self):
        monday = date(2026, 1, 5)
        self.assertTrue(schedule_matches({"type": "daily"}, monday))
        self.assertTrue(schedule_matches({"type": "weekdays", "days": [0]}, monday))
        self.assertFalse(schedule_matches({"type": "weekdays", "days": [1]}, monday))
        self.assertTrue(schedule_matches({"type": "dates", "dates": ["01-05"]}, monday))
        self.assertTrue(schedule_matches({"type": "dates", "dates": ["2026-01-05"]}, monday))
        self.assertTrue(schedule_matches(
            {"type": "range", "start": "2026-01-01", "end": "2026-01-10"}, monday
        ))
        self.assertFalse(schedule_matches(
            {"type": "range", "start": "2026-01-06", "end": "2026-01-10"}, monday
        ))

    def test_execution_day_boundaries(self):
        runtime = {"daily_reset_at": "04:00"}
        self.assertEqual(execution_day(runtime, datetime(2026, 12, 14, 3, 59)), date(2026, 12, 13))
        self.assertEqual(execution_day(runtime, datetime(2026, 12, 14, 4, 0)), date(2026, 12, 14))
        self.assertEqual(execution_day(runtime, datetime(2026, 12, 14, 4, 1)), date(2026, 12, 14))
        self.assertEqual(
            execution_day({"daily_reset_at": "00:00"}, datetime(2026, 12, 14, 0, 0)),
            date(2026, 12, 14),
        )

    def test_validation_rejects_invalid_steps_and_duplicate_ids(self):
        config = default_config()
        config["tasks"][0]["steps"] = [{"type": "tap", "x": 1.1, "y": 0.5}]
        with self.assertRaises(ConfigError):
            validate(config)

        config = default_config()
        config["tasks"].append(copy.deepcopy(config["tasks"][0]))
        with self.assertRaises(ConfigError):
            validate(config)

    def test_validation_accepts_nested_repeat_and_if_image(self):
        config = default_config()
        config["tasks"].append({
            "id": "parser_test",
            "name": "Parser test",
            "kind": "custom",
            "enabled": True,
            "schedule": {"type": "daily"},
            "frequency": "every_run",
            "steps": [{
                "type": "repeat",
                "times": 2,
                "steps": [{
                    "type": "if_image",
                    "image": "home.png",
                    "then": [{"type": "sleep", "seconds": 0}],
                    "else": [{"type": "key", "code": 4}],
                }],
            }],
        })
        validate(config)


if __name__ == "__main__":
    unittest.main()
