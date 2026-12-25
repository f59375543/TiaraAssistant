import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tests.unit.runner_execution_test import fixture_config, validate_report
from tiara.core.errors import EquipmentFull, NavigationError, SkipTask
from tiara.execution.runner import ExecutionRunner
from tiara.tasks import battle, expeditions, navigation, rewards
from tools.replay_report import ReplayDevice, daily_plans, read, virtual_pages


class TaskPathsTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.trace = []
        self.waits = []
        self.runner = ExecutionRunner(fixture_config(), folder.name, device=ReplayDevice(self.trace),
                                      sleep=self.waits.append, log=lambda _: None)
        self.scenarios = read(Path(__file__).with_name("scenarios.json"))
        self.pages = self.scenarios["pages"]
        self.modules = SimpleNamespace(Navigation=navigation.Navigation, Frame=navigation.Frame,
                                       navigation=navigation, battle=battle)

    def frames(self, sequence):
        return virtual_pages(self.pages, iter(sequence.split()), self.modules, self.trace)

    def taps(self):
        return [event[1:] for event in self.trace if event[0] == "tap"]

    def enable_only(self, *ids):
        for task in self.runner.config["tasks"]:
            task["enabled"] = task["id"] in ids

    def test_daily_plan_and_same_day_repeat_keep_sequences_aligned(self):
        first, repeat = daily_plans(self.runner.config, dict(self.scenarios, export=None),
                                    self.modules, ExecutionRunner, "candidate")
        self.assertEqual((first["status"], repeat["status"]), ("success", "success"))
        self.assertEqual([len(first["tasks"]), len(repeat["tasks"])], [17, 7])
        self.assertIn("刚确认普通体力 24", first["tasks"][11]["message"])

    def test_daily_social_handoff_does_not_repeat_home_ocr(self):
        self.enable_only("mail", "guild_daily", "resonance_refresh")
        self.pages["home"] += self.pages["social"]
        self.pages["mail"] += self.pages["home"]
        self.pages["joined"] += self.pages["home"]
        events = []
        self.runner.on_event = events.append
        with self.frames("home home messages mail mail mail mail mail home guild_link joined home shop resonance none"):
            result = self.runner.run()
        self.assertEqual([row["status"] for row in result["tasks"]], ["skipped"] * 3)
        self.assertEqual([e["task_id"] for e in events if e.get("kind") == "navigation_reused"],
                         ["guild_daily", "resonance_refresh"])
        self.assertEqual(self.trace.count(["frame", "home"]), 4)
        self.assertEqual(self.waits.count(1.2), 1)
        self.assertIsNone(validate_report(self.runner.run_dir / "runs" / result["run_id"], 0))

    def test_stale_handoff_and_missing_sidebar_use_fresh_frames(self):
        game = rewards.Rewards(self.runner)
        with self.frames("dialog home home shop shop gifts priced"):
            self.runner.entry_page = (*game._page(), navigation.time.monotonic() - 3)
            with self.assertRaisesRegex(SkipTask, "价格不是 0"):
                game.free_gift({})
        self.assertEqual(self.trace.count(["frame", "shop"]), 2)
        self.assertIn(1.2, self.waits)
        self.assertEqual(self.taps()[0], [1008, 122])

    def test_resonance_handoff_still_rechecks_gift_price(self):
        self.enable_only("resonance_refresh", "free_gift")
        self.pages["houses"] = [["崩坏屋", 55, 273], ["共鸣屋", 54, 368], ["回收屋", 57, 464]]
        self.pages["refreshed"] = self.pages["houses"] + self.pages["once"]
        events = []
        self.runner.on_event = events.append
        with self.frames("home home shop resonance twice free refreshed shop gifts priced"):
            result = self.runner.run()
        self.assertEqual([r["status"] for r in result["tasks"]], ["success", "skipped"])
        self.assertIn("价格不是 0", result["tasks"][1]["message"])
        self.assertEqual([e["task_id"] for e in events if e.get("kind") == "navigation_reused"], ["free_gift"])
        self.assertEqual(self.taps().count([120, 234]), 1)

    def test_shop_transition_reuses_fallback_frame_but_still_checks_price(self):
        self.pages["houses"] = [["崩坏屋", 55, 273], ["共鸣屋", 54, 368], ["回收屋", 57, 464]]
        with self.frames("houses transition shop gifts priced"):
            with self.assertRaisesRegex(SkipTask, "价格不是 0"):
                rewards.Rewards(self.runner).free_gift({})
        self.assertEqual(self.trace.count(["frame", "shop"]), 1)
        self.assertEqual(self.taps()[:2], [[120, 234], [708, 326]])
        self.assertNotIn([1488, 82], self.taps())

    def test_ambiguous_second_shop_frame_takes_original_home_route(self):
        self.pages["houses"] = [["崩坏屋", 55, 273], ["共鸣屋", 54, 368], ["回收屋", 57, 464]]
        self.pages["two_shops"] = self.pages["home"] + self.pages["shop"] + [["礼包商店", 700, 280]]
        with self.frames("houses transition two_shops home shop"):
            rewards.Rewards(self.runner)._shop("礼包商店", (420, 165, 860, 410))
        self.assertEqual(self.taps(), [[120, 234], [1008, 122], [1488, 82], [708, 326]])

    def test_blocked_or_selected_shop_route_takes_new_frame(self):
        ids = ["resonance_refresh", "free_gift"]
        self.enable_only(*ids)
        for task in self.runner.config["tasks"]:
            if task["enabled"]:
                task["frequency"] = "every_run"
        self.pages["houses"] = [["崩坏屋", 55, 273], ["共鸣屋", 54, 368], ["回收屋", 57, 464]]
        for kwargs, overlay in (({}, [["取消", 993, 610]]), ({"task_ids": ids}, []), ({"force": True}, [])):
            self.pages["empty_shop"] = self.pages["houses"] + self.pages["none"] + overlay
            events = []
            self.runner.on_event = events.append
            with self.subTest(kwargs=kwargs), self.frames("home home shop resonance empty_shop houses shop gifts priced"):
                result = self.runner.run(**kwargs)
                self.assertEqual([r["status"] for r in result["tasks"]], ["skipped", "skipped"])
                self.assertFalse(any(e.get("kind") == "navigation_reused" for e in events))

    def test_quick_battles_share_navigation_only_then_open_expeditions(self):
        self.enable_only("familiar_love", "axis_garden", "expeditions")
        self.pages["axis_done"] += self.pages["home"]
        events = []
        self.runner.on_event = events.append
        with self.frames("home home picker rift stages familiar_two quick_button quick_two quick_result stages "
                         "familiar stages axis axis_one quick_one quick_result axis axis_done "
                         "home tabs full full full full"):
            result = self.runner.run()
        self.assertEqual([r["status"] for r in result["tasks"]], ["success"] * 3)
        self.assertEqual([r["result"]["quick_battle"]["battles"] for r in result["tasks"][:2]], [2, 1])
        self.assertEqual([e["task_id"] for e in events if e.get("kind") == "navigation_reused"],
                         ["axis_garden", "expeditions"])
        self.assertEqual(self.trace.count(["frame", "familiar"]), 1)
        self.assertEqual(self.trace.count(["frame", "axis_done"]), 1)
        self.assertEqual(self.taps().count([84, 202]), 1)

    def test_all_running_and_empty_rewards_keep_low_balance_on_task_panel(self):
        self.reward_chain("every_run", "expeditions", "stamina_farm", "bonus_double_stamina", "weekly_rewards")
        for label in ("timer", "daily", "weekly"):
            self.pages[label] += self.pages["tabs"] + self.pages["home"] + [["体力19/205", 307, 96]]
        events = []
        self.runner.on_event = events.append
        with self.frames("tabs " + "timer " * 6 + "daily " * 5 + "weekly " * 6), \
                patch.object(rewards, "time") as clock:
            clock.monotonic.side_effect = [0, 6.1, 7, 13.1]
            result = self.runner.run()
        self.assertEqual([r["status"] for r in result["tasks"]], ["success"] + ["skipped"] * 7)
        self.assertEqual([r["action_count"] for r in result["tasks"]], [4, 0, 0, 2, 2, 0, 0, 0])
        self.assertEqual([e["task_id"] for e in events if e.get("kind") == "navigation_reused"],
                         ["stamina_farm", "weekly_rewards", "stamina_farm_after_presence"])
        self.assertEqual([e["value"] for e in events if e.get("source") == "panel" and e["confirmed"]], [19, 19])
        self.assertNotIn(2.5, self.waits)
        self.assertIn("不足 25", result["tasks"][1]["message"])
        self.assertIn("不足 50", result["tasks"][5]["message"])
        self.assertIsNone(validate_report(self.runner.run_dir / "runs" / result["run_id"], 0))

    def test_running_expeditions_handoff_to_presence_on_repeat(self):
        self.enable_only("expeditions", "presence")
        self.pages["running"] = [["已接取的探险数1/10", 320, 184]] + self.pages["timer"][1:] + self.pages["tabs"]
        events = []
        self.runner.on_event = events.append
        with self.frames("tabs running running running running daily receipt daily daily"):
            result = self.runner.run()
        self.assertEqual([r["status"] for r in result["tasks"]], ["success", "success"])
        self.assertEqual([e["task_id"] for e in events if e.get("kind") == "navigation_reused"], ["presence"])
        self.assertEqual(self.trace.count(["frame", "tabs"]), 1)

    def test_expedition_claim_only_hands_off_navigation_not_the_balance(self):
        self.enable_only("expeditions", "stamina_farm")
        self.pages["pickup"][0][0] = "已接取的探险数2/10"
        self.pages["received"] = [["获得奖励", 700, 240]]
        self.pages["running"] = ([["已接取的探险数1/10", 320, 184], ["体力19/205", 307, 96]]
                                 + self.pages["timer"][1:] + self.pages["tabs"] + self.pages["home"])
        events = []
        self.runner.on_event = events.append
        with self.frames("tabs pickup received running running running running home below_first_clear below_first_clear"):
            result = self.runner.run()
        self.assertEqual(result["tasks"][0]["result"]["expeditions"], {"claimed": 1, "dispatched": 0})
        self.assertEqual(result["tasks"][1]["result"], {"low_stamina": 24})
        self.assertEqual([e["task_id"] for e in events if e.get("kind") == "navigation_reused"], ["stamina_farm"])
        self.assertFalse(any(e.get("source") == "panel" for e in events))

    def test_panel_value_near_threshold_changing_or_unreadable_returns_home(self):
        self.enable_only("presence", "stamina_farm_after_presence")
        base = self.pages["daily"] + self.pages["tabs"] + self.pages["home"]
        for label, sequence in (("low", ""), ("double", ""), ("below_first_clear", "fifty daily ")):
            self.pages["daily"] = base + self.pages[label]
            with self.subTest(label=label), self.frames("tabs " + "daily " * 5 + sequence + "home low low"), \
                    patch.object(rewards, "time") as clock:
                clock.monotonic.side_effect = [0, 6.1]
                result = self.runner.run()
                self.assertEqual(result["tasks"][-1]["result"], {"low_stamina": 49})
                self.assertEqual(result["tasks"][-1]["action_count"], 1)

    def test_receipt_or_explicit_run_never_inherits_panel_balance(self):
        ids = ["presence", "stamina_farm_after_presence"]
        self.enable_only(*ids)
        self.pages["daily"] += self.pages["tabs"] + self.pages["home"] + self.pages["below_first_clear"]
        for kwargs in ({}, {"force": True}, {"task_ids": ids}):
            pages = "daily " * 5 + "home " if kwargs else "daily receipt daily daily "
            with self.subTest(kwargs=kwargs), self.frames("tabs " + pages + "home low low"), \
                    patch.object(rewards, "time") as clock:
                clock.monotonic.side_effect = [0, 6.1]
                result = self.runner.run(**kwargs)
                self.assertEqual(result["tasks"][0]["status"], "skipped" if kwargs else "success")
                self.assertEqual(result["tasks"][-1]["result"], {"low_stamina": 49})
                self.assertEqual(result["tasks"][-1]["action_count"], 1)

    def test_claimed_panels_pass_navigation_but_never_use_pre_refill_balance(self):
        self.enable_only("presence", "weekly_rewards", "stamina_farm_after_presence")
        for label in ("daily", "weekly"):
            self.pages[label] += self.pages["tabs"] + self.pages["home"] + self.pages["below_first_clear"]
        self.pages["home"] += self.pages["fifty"]
        events = []
        self.runner.on_event = events.append
        with self.frames("tabs daily receipt daily daily weekly receipt weekly weekly "
                         "home fifty picker activity map bonus fifty fifty_cost50 fifty fifty_cost50 "
                         "start hud settled home home low low"):
            result = self.runner.run()
        self.assertEqual([r["status"] for r in result["tasks"]], ["success"] * 3)
        self.assertEqual([e["task_id"] for e in events if e.get("kind") == "navigation_reused"],
                         ["weekly_rewards", "stamina_farm_after_presence"])
        self.assertFalse(any(e.get("source") == "panel" for e in events))
        self.assertEqual(result["tasks"][-1]["result"]["stamina_farm"]["runs"], 1)

    def test_missing_weekly_tab_in_handoff_gets_a_new_observation(self):
        self.enable_only("presence", "weekly_rewards")
        self.pages["daily"] += [self.pages["tabs"][0], self.pages["tabs"][2]]
        with self.frames("tabs " + "daily " * 5 + "tabs weekly receipt weekly weekly"), \
                patch.object(rewards, "time") as clock:
            clock.monotonic.side_effect = [0, 6.1, 7]
            result = self.runner.run()
        self.assertEqual([r["status"] for r in result["tasks"]], ["skipped", "success"])
        self.assertEqual(self.trace.count(["frame", "tabs"]), 2)

    def test_presence_refill_before_empty_weekly_still_runs_bonus(self):
        self.enable_only("presence", "weekly_rewards", "stamina_farm_after_presence")
        self.pages["daily"] += self.pages["below_first_clear"]
        self.pages["weekly"] += self.pages["tabs"] + self.pages["home"] + self.pages["fifty"]
        self.pages["price"] = self.pages["fifty"] + self.pages["cost50"] + self.pages["assist"]
        with self.frames("tabs daily receipt daily daily tabs " + "weekly " * 5 +
                         "home fifty fifty picker activity map bonus fifty price fifty price start "
                         "hud settled home home low low"), patch.object(rewards, "time") as clock:
            clock.monotonic.side_effect = [0, 7, 13.1]
            result = self.runner.run()
        self.assertEqual([r["status"] for r in result["tasks"]], ["success", "skipped", "success"])
        self.assertEqual(result["tasks"][-1]["result"]["stamina_farm"]["runs"], 1)

    def test_castle_transition_checks_new_frame_before_retry(self):
        self.pages["castle"] = []
        game = battle.Battle(self.runner)

        def match(frame, name, region, threshold=0.94):
            if frame.label == "castle" and name == "battle_reset.png":
                frame.pixels[195, 1342] = 255
                return 1342, 195, 0.99

        for count, taps in ((1, 1), (2, 1), (3, 2)):
            self.trace.clear()
            with self.subTest(count=count), self.frames("castle " * count + "picker"), \
                    patch.object(game, "_asset", side_effect=match):
                game._open_activities()
                self.assertEqual(self.taps().count([1610, 234]), taps)
                self.assertEqual(self.taps()[-1], [144, 404])

    def test_rift_uses_complete_labels_without_a_second_ocr_pass(self):
        with self.frames("home home picker rift stages"):
            entry = battle.Battle(self.runner)._rift("使魔的爱")
        self.assertEqual(entry.text, "使魔的爱")
        reads = [e[1] for e in self.trace[self.trace.index(["frame", "rift"]):] if e[0] == "ocr"]
        self.assertEqual(reads, [[0, 0, 1600, 900]] * 2)

    def test_stable_page_without_receipt_skips_before_intermittent_miss(self):
        with self.frames("daily daily daily daily daily daily daily transition daily daily daily"), \
                patch.object(rewards, "time") as clock:
            clock.monotonic.side_effect = [0, 5.4, 6.9]
            with self.assertRaisesRegex(SkipTask, "未见本次领取回执"):
                rewards.Rewards(self.runner)._claim_task_rewards("存在感")
        self.assertEqual(len(self.taps()), 1)
        self.assertEqual(self.trace.count(["frame", "daily"]), 6)

    def test_receipt_after_four_fast_frames_is_still_claimed(self):
        with self.frames("weekly weekly weekly weekly weekly receipt weekly weekly"), \
                patch.object(rewards, "time") as clock:
            clock.monotonic.side_effect = [0, 4]
            rewards.Rewards(self.runner)._claim_task_rewards("每周")
        self.assertEqual(len(self.taps()), 2)

    def test_only_intermediate_receipt_checks_use_the_header(self):
        for label, page in (("存在感", "daily"), ("每周", "weekly")):
            self.trace.clear()
            with self.subTest(page=page), self.frames((page + " ") * 5), patch.object(rewards, "time") as clock:
                clock.monotonic.side_effect = [0, 6.1]
                with self.assertRaisesRegex(SkipTask, "未见本次领取回执"):
                    rewards.Rewards(self.runner)._claim_task_rewards(label)
            self.assertEqual([e[1][3] for e in self.trace if e[0] == "ocr"], [900, 900, 370, 370, 900])
            self.assertEqual(len(self.taps()), 1)

    def test_receipt_header_confirms_compact_before_tapping_backdrop(self):
        self.pages["compact"] = self.pages["daily"] + [
            ["已领取以下奖励", 735, 221], ["点击空白处关闭", 736, 645]]
        with self.frames("daily daily compact daily daily"):
            rewards.Rewards(self.runner)._claim_task_rewards("存在感")
        self.assertEqual(self.taps()[1:], [[1740, 888]])
        self.assertEqual(self.trace.count(["frame", "compact"]), 1)
        self.assertEqual([e[1][3] for e in self.trace if e[0] == "ocr"], [900, 900, 370, 900, 900, 900])

    def test_compact_receipt_requires_hint_and_two_return_frames(self):
        self.pages["title"] = self.pages["weekly"] + [["已领取以下奖励", 735, 221]]
        self.pages["compact"] = self.pages["title"] + [["点击空白处关闭", 736, 645]]
        with self.frames("weekly title compact compact compact weekly transition weekly weekly"):
            rewards.Rewards(self.runner)._claim_task_rewards("每周")
        self.assertEqual(self.taps()[1:], [[1740, 888], [1740, 888]])
        self.assertEqual(self.trace.count(["frame", "weekly"]), 4)
        self.assertLess(self.trace.index(["frame", "compact"]), self.trace.index(["tap", 1740, 888]))
        self.trace.clear()
        with self.frames("weekly " + "compact " * 10), self.assertRaisesRegex(RuntimeError, "未能核实返回"):
            rewards.Rewards(self.runner)._claim_task_rewards("每周")
        self.assertEqual(len(self.taps()), 3)

    def test_mail_accepts_late_receipt_and_finishes_on_a_full_frame(self):
        self.pages["mail"] += self.pages["home"]
        with self.frames("home home mail mail mail_receipt mail mail mail mail home"):
            result = rewards.Rewards(self.runner).claim_mail({})
        self.assertTrue(result["claimed"])
        self.assertEqual(self.trace.count(["frame", "mail_receipt"]), 1)
        self.assertEqual([e[1][3] for e in self.trace if e[0] == "ocr"][-5:], [900, 370, 370, 900, 900])
        self.assertEqual(self.taps().count([1812, 888]), 1)

    def reward_chain(self, frequency, *extra):
        chain = ["presence", "stamina_farm_after_presence", "daily_rewards", "stamina_farm_after_presence_2"]
        self.enable_only(*chain, *extra)
        for task in self.runner.config["tasks"]:
            if task["id"] == "daily_rewards":
                task["frequency"] = frequency
        return chain

    def test_one_stamina_short_rechecks_even_if_automatic_repeat_was_skipped(self):
        chain = self.reward_chain("every_run")
        empty = "tabs " + "daily " * 11
        low = "home home low low "
        with self.frames(empty + low + low):
            result = self.runner.run()
        self.assertEqual([row["status"] for row in result["tasks"]], ["skipped"] * 4)
        self.assertEqual(result["tasks"][2]["action_count"], 0)
        self.assertIn("跳过重复领取", result["tasks"][2]["message"])
        self.assertEqual(self.trace.count(["frame", "low"]), 4)
        self.assertIsNone(validate_report(self.runner.run_dir / "runs" / result["run_id"], 0))
        with self.frames(empty + low + "tabs daily receipt daily daily " + low):
            selected = self.runner.run(task_ids=chain)
        self.assertEqual(selected["tasks"][2]["status"], "success")

    def test_last_bonus_uses_low_balance_only_after_an_untouched_repeat(self):
        self.reward_chain("every_run")
        self.pages["small"] = [["体力15/205", 307, 96]]
        first = "tabs " + "daily " * 11 + "home home small small "
        with self.frames(first):
            result = self.runner.run()
        self.assertIn("刚确认普通体力 15", result["tasks"][-1]["message"])
        self.assertEqual(self.trace.count(["frame", "small"]), 2)
        self.assertNotIn("last_step", result["tasks"][-1])
        self.assertIsNone(validate_report(self.runner.run_dir / "runs" / result["run_id"], 0))
        with self.frames(first + "tabs daily receipt daily daily home home low low"):
            forced = self.runner.run(force=True)
        self.assertEqual(forced["tasks"][2]["status"], "success")
        self.assertEqual(forced["tasks"][-1]["result"]["low_stamina"], 49)

    def test_last_bonus_never_suppresses_a_configured_first_clear(self):
        self.reward_chain("every_run")
        for task in self.runner.config["tasks"]:
            if task["id"] == "stamina_farm_after_presence_2":
                task["steps"][0]["options"]["first_clear"] = "auto"
        with self.frames("tabs " + "daily " * 11 + "home home " + "below_first_clear " * 2
                         + "home below_first_clear below_first_clear"):
            result = self.runner.run()
        self.assertIn("不足 25", result["tasks"][-1]["message"])
        self.assertEqual(self.trace.count(["frame", "below_first_clear"]), 4)

    def test_daily_claim_is_not_suppressed_and_restored_stamina_allows_battle(self):
        self.reward_chain("once_per_day")
        self.pages["price"] = self.pages["fifty"] + self.pages["cost50"] + self.pages["assist"]
        with self.frames("tabs " + "daily " * 11 + "home home low low tabs daily receipt daily daily "
                         "home home fifty fifty picker activity map bonus "
                         "fifty price fifty price start hud settled home home low low"):
            result = self.runner.run()
        self.assertEqual([row["status"] for row in result["tasks"]], ["skipped", "skipped", "success", "success"])
        self.assertEqual(result["tasks"][-1]["result"]["stamina_farm"]["runs"], 1)

    def test_empty_weekly_does_not_invalidate_presence_check(self):
        self.reward_chain("every_run")
        for task in self.runner.config["tasks"]:
            if task["id"] == "weekly_rewards":
                task["enabled"] = True
        empty = "tabs " + "daily " * 11 + "tabs " + "weekly " * 11
        with self.frames(empty + "home home low low home low low"):
            result = self.runner.run()
        self.assertEqual([row["status"] for row in result["tasks"]], ["skipped"] * 5)
        self.assertEqual(result["tasks"][-2]["action_count"], 0)
        self.assertIn("跳过重复领取", result["tasks"][-2]["message"])
        self.assertEqual(self.trace.count(["frame", "low"]), 4)

    def test_weekly_receipt_keeps_second_presence_check(self):
        self.reward_chain("every_run")
        for task in self.runner.config["tasks"]:
            if task["id"] == "weekly_rewards":
                task["enabled"] = True
        with self.frames("tabs " + "daily " * 11 + "tabs weekly receipt weekly weekly home home low low "
                         "tabs daily receipt daily daily home home low low"):
            result = self.runner.run()
        self.assertEqual([row["status"] for row in result["tasks"]],
                         ["skipped", "success", "skipped", "success", "skipped"])

    def test_dispatch_uses_new_timer_after_two_unchanged_counts(self):
        with self.frames("tabs dispatch dispatch dispatch dispatch team team timer timer full"):
            result = expeditions.Expeditions(self.runner).expeditions({})
        self.assertEqual(result["dispatched"], 1)
        self.assertEqual(self.runner.details["expedition_dispatch"]["verification"], "target_timer")
        self.assertEqual(sum(e[0] == "swipe" for e in self.trace), 3)
        self.assertEqual(self.trace.count(["frame", "timer"]), 2)

    def test_dispatch_searches_below_first_and_rewinds_from_the_matching_frame(self):
        self.pages["other"] = self.pages["dispatch"][:1]
        with self.frames("tabs dispatch dispatch dispatch dispatch team team other other timer full"):
            result = expeditions.Expeditions(self.runner).expeditions({})
        self.assertEqual(result["dispatched"], 1)
        self.assertEqual(self.runner.details["expedition_dispatch"]["remaining_seconds"], 3599)
        self.assertEqual([e[2] for e in self.trace if e[0] == "swipe"], [924, 924, 360, 924, 360])

    def test_dispatch_rechecks_above_after_reaching_bottom(self):
        self.pages["other"] = self.pages["dispatch"][:1]
        with self.frames("tabs dispatch dispatch dispatch dispatch team team other other other timer full"):
            result = expeditions.Expeditions(self.runner).expeditions({})
        self.assertEqual(result["dispatched"], 1)
        self.assertEqual(self.runner.details["expedition_dispatch"]["verification"], "target_timer")

    def test_dispatch_rejects_stale_or_ambiguous_timers(self):
        self.pages["stale"] = self.pages["timer"][:2] + [["剩余时间00:21:00", 691, 413]]
        self.pages["duplicate"] = self.pages["timer"] + [["远征一", 381, 600], ["剩余时间00:59:58", 691, 713]]
        for label in ("stale", "duplicate"):
            with self.subTest(label=label), self.frames("tabs dispatch dispatch dispatch dispatch team team "
                                                       + (label + " ") * 5):
                with self.assertRaisesRegex(RuntimeError, "未核实探险派遣结果"):
                    expeditions.Expeditions(self.runner).expeditions({})
                self.assertEqual(self.runner.details["expeditions"]["dispatched"], 0)

    def test_axis_batches_return_to_map_then_detail_without_home(self):
        with self.frames("home home picker rift stages axis axis_four quick_three "
                         "quick_result axis axis_one quick_one quick_result axis_done axis_done"):
            result = battle.Battle(self.runner).quick_battle({"stage": "虚轴之庭"})
        self.assertEqual(result, {"operations": 2, "battles": 4, "remaining_free": 0})
        self.assertEqual(self.trace.count(["frame", "home"]), 2)

    def test_rift_shortcut_still_rejects_unchanged_allowance(self):
        with self.frames("home home picker rift stages familiar_two quick_button quick_two "
                         "quick_result stages familiar_two"):
            with self.assertRaisesRegex(RuntimeError, "免费次数未按确认的战斗次数减少"):
                battle.Battle(self.runner).quick_battle({"stage": "使魔的爱"})

    def test_home_after_settlement_reopens_rift(self):
        with self.frames("home home home picker rift stages familiar"):
            game = battle.Battle(self.runner)
            game._open_quick_detail("使魔的爱", after_result=True)
            self.assertEqual(game._quick_allowance("使魔的爱", allow_zero=True), 0)

    def test_gift_direct_from_resonance_keeps_price_checks(self):
        self.pages["houses"] = [["崩坏屋", 55, 273], ["共鸣屋", 54, 368], ["回收屋", 57, 464]]
        with self.frames("houses shop gifts priced"):
            with self.assertRaisesRegex(SkipTask, "价格不是 0"):
                rewards.Rewards(self.runner).free_gift({})
        self.assertEqual(self.taps(), [[120, 234], [708, 326], [192, 484]])
        with self.frames("houses home home home shop gifts zero order purchased"):
            rewards.Rewards(self.runner).free_gift({})
        self.assertIn([1488, 82], self.taps())

    def test_gift_stops_after_two_stationary_swipes_but_checks_the_last_frame(self):
        with self.frames("home home shop gifts shop shop shop"):
            with self.assertRaisesRegex(SkipTask, "未找到零时馈礼"):
                rewards.Rewards(self.runner).free_gift({})
        self.assertEqual(sum(e[0] == "swipe" for e in self.trace), 2)
        self.trace.clear()
        with self.frames("home home shop gifts shop shop zero order purchased"):
            rewards.Rewards(self.runner).free_gift({})
        self.assertEqual(sum(e[0] == "swipe" for e in self.trace), 2)

    def test_gift_ignores_animated_cards_and_countdowns_without_repeating_full_ocr(self):
        for i, label in enumerate(("items", "promo_fade", "promo_next")):
            self.pages[label] = [["每日礼包", 404 + i, 274], ["材料礼包", 910, 275 + i],
                                 [f"剩余时间00:10:0{i}", 789, 576]]
        with self.frames("home home shop gifts items promo_fade promo_next"):
            with self.assertRaisesRegex(SkipTask, "未找到零时馈礼"):
                rewards.Rewards(self.runner).free_gift({})
        self.assertEqual(sum(e[0] == "swipe" for e in self.trace), 2)
        scan = self.trace[self.trace.index(["frame", "items"]):]
        self.assertEqual([e[1] for e in scan if e[0] == "ocr"], [[230, 180, 1500, 820]] * 3)

    def test_gift_keeps_searching_when_names_move_and_checks_inventory(self):
        for i, label in enumerate(("items", "middle", "last")):
            self.pages[label] = [["每日礼包", 405, 530 - 80 * i], ["材料礼包", 910, 530 - 80 * i]]
        with self.frames("home home shop gifts items middle last zero order purchased"):
            rewards.Rewards(self.runner).free_gift({})
        self.assertEqual(sum(e[0] == "swipe" for e in self.trace), 3)
        with self.frames("home home shop gifts items full_inventory"):
            with self.assertRaises(EquipmentFull):
                rewards.Rewards(self.runner).free_gift({})

    def test_rift_checks_below_first_and_reverses_without_repeating_the_edge(self):
        self.pages["other"] = [["其他活动", 1100, 332]]
        with self.frames("home home picker other rift stages"):
            entry = battle.Battle(self.runner)._rift("使魔的爱")
        self.assertEqual(entry.text, "使魔的爱")
        self.assertEqual([e[2] for e in self.trace if e[0] == "swipe"], [888])
        self.trace.clear()
        with self.frames("home home picker other other rift stages"):
            entry = battle.Battle(self.runner)._rift("使魔的爱")
        self.assertEqual(entry.text, "使魔的爱")
        self.assertEqual([e[2] for e in self.trace if e[0] == "swipe"], [888, 420])
        self.trace.clear()
        with self.frames("picker other other activity map"):
            bonus = battle.Battle(self.runner)._activity(locate_bonus=True)
        self.assertEqual(bonus.text, "BONUS")
        self.assertEqual([e[2] for e in self.trace if e[0] == "swipe"], [420, 888])

    def test_shop_standalone_and_paid_refresh(self):
        with self.frames("home home shop resonance twice paid"):
            with self.assertRaisesRegex(RuntimeError, "未确认本次为免费"):
                rewards.Rewards(self.runner).refresh_resonance({})
        self.assertFalse(self.runner.details["refresh_resonance"]["submitted"])
        self.assertEqual(self.trace.count(["frame", "shop"]), 1)

    def test_familiar_to_axis_checks_returned_map_before_tapping(self):
        with self.frames("familiar stages axis exhausted"):
            with self.assertRaisesRegex(SkipTask, "免费次数"):
                battle.Battle(self.runner).quick_battle({"stage": "虚轴之庭"})
        self.assertEqual(self.taps(), [[84, 202], [1404, 557], [1020, 792]])
        self.trace.clear()
        with self.frames("familiar home home picker rift stages axis exhausted"):
            with self.assertRaisesRegex(SkipTask, "免费次数"):
                battle.Battle(self.runner).quick_battle({"stage": "虚轴之庭"})
        self.assertEqual(self.taps().count([1146, 84]), 1)

    def test_late_or_ambiguous_shortcut_button_requires_fresh_frame(self):
        self.pages["ambiguous"] = self.pages["axis_four"] + [["快捷战斗", 1320, 805]]
        with self.frames("home home picker rift stages axis ambiguous quick_button quick_three "
                         "quick_result axis axis_one quick_one quick_result axis_done axis_done"):
            result = battle.Battle(self.runner).quick_battle({"stage": "虚轴之庭"})
        self.assertEqual(result["battles"], 4)
        self.assertEqual(self.trace.count(["frame", "quick_button"]), 1)
        with self.frames("home home picker rift stages familiar_two full_inventory"):
            with self.assertRaises(EquipmentFull):
                battle.Battle(self.runner).quick_battle({"stage": "使魔的爱"})

    def test_extra_bonus_opens_home_once_and_rechecks_double_on_detail(self):
        with self.frames("home home normal normal extra extra picker activity map bonus double double"):
            with self.assertRaisesRegex(SkipTask, "双倍体力不足"):
                battle.Battle(self.runner).bonus_double_stamina({})
        self.assertEqual(self.trace.count(["frame", "home"]), 2)
        self.assertEqual(self.trace.count(["frame", "map"]), 1)
        self.assertEqual(self.trace.count(["frame", "normal"]), 2)
        self.assertEqual(self.trace.count(["frame", "double"]), 2)

    def test_auto_first_clear_can_fight_23_below_bonus_threshold(self):
        self.pages["second"] = self.pages["map"] + [["2-2", 940, 200], ["2-3", 1270, 473]]
        for stage, score in (("2-1", 100), ("2-2", 100), ("2-3", 0)):
            self.pages[stage] = [[stage, 840, 161], [f"最高得分{score}", 818, 211]]
        self.pages["cost25"] = [["消耗体力25", 893, 671]]
        sequence = ("home home balance balance picker activity clears "
                    "clears score11 clears score12 clears score13 clears 2-1 second 2-2 second 2-3 2-3 "
                    "cost25 balance balance assist start hud settled home home left left")
        for balance in (25, 34, 49):
            self.pages["balance"] = [[f"体力{balance}/205", 307, 96]]
            self.pages["left"] = [[f"体力{balance - 25}/205", 307, 96]]
            self.trace.clear()
            self.runner.details = {}
            with self.subTest(balance=balance), self.frames(sequence):
                result = battle.Battle(self.runner).stamina_farm({"first_clear": "auto"})
                self.assertEqual(result["runs"], 0)
                self.assertEqual(result["final_stamina"], balance - 25)
                self.assertEqual(self.runner.details["settled_stages"], ["2-3"])
                self.assertIn(["stage_labels", "2-3", False], self.trace)
                self.assertEqual(self.trace.count(["frame", "start"]), 1)
                self.assertEqual(self.trace.count(["frame", "settled"]), 1)
                self.assertNotIn(["stage_labels", "2-4", False], self.trace)
                self.assertNotIn(["stage_labels", "BONUS", False], self.trace)

    def test_ranked_map_and_settlement_report_survive_zero_bonus(self):
        for task in self.runner.config["tasks"]:
            task["enabled"] = task["id"] in ("stamina_farm", "bonus_double_stamina")
        self.pages["second"] = self.pages["map"] + [["2-1", 590, 472], ["2-2", 940, 200], ["2-3", 1270, 473]]
        self.pages["unrated"] = [["2-3", 840, 161], ["最高得分0", 818, 211]]
        self.pages["cost25"] = [["消耗体力25", 893, 671]]
        self.pages["balance"] = [["体力36/205", 307, 96]]
        self.pages["left"] = [["体力11/205", 307, 96]]
        with self.frames("home home balance balance picker activity clears clears second "
                         "unrated unrated cost25 balance balance assist start hud settled home home left left"), \
                patch.object(battle.Battle, "_rank_s", side_effect=lambda hit: hit.text != "2-3"):
            result = self.runner.run()
        ordinary, extra = result["tasks"]
        self.assertEqual(ordinary["status"], "success")
        self.assertEqual(ordinary["result"]["settled_stages"], ["2-3"])
        self.assertEqual(ordinary["result"]["stamina_farm"]["runs"], 0)
        self.assertIn("2-3 已结算；BONUS 0 次；普通体力 11", ordinary["message"])
        self.assertEqual((extra["status"], extra["action_count"]), ("skipped", 0))
        self.assertIn("刚确认普通体力 11", extra["message"])
        self.assertEqual(self.trace.count(["frame", "second"]), 1)
        self.assertEqual(self.trace.count(["frame", "left"]), 2)
        self.assertIsNone(validate_report(self.runner.run_dir / "runs" / result["run_id"], 0))

    def test_extra_bonus_rechecks_when_one_stamina_short(self):
        for task in self.runner.config["tasks"]:
            task["enabled"] = task["id"] in ("stamina_farm", "bonus_double_stamina")
            if task["id"] == "stamina_farm":
                task["steps"][0]["options"]["first_clear"] = False
        with self.frames("home home low low home fifty fifty double double"):
            result = self.runner.run()
        self.assertIn("双倍体力 49", result["tasks"][-1]["message"])
        self.assertEqual(self.trace.count(["frame", "fifty"]), 2)

    def test_first_clear_and_bonus_have_separate_stamina_limits(self):
        for enabled, frame, message in (("auto", "below_first_clear", "不足 25，已停止自动首通"),
                                        (False, "low", "不足 50，已停止 BONUS")):
            with self.subTest(first_clear=enabled), self.frames(f"home home {frame} {frame}"):
                with self.assertRaisesRegex(SkipTask, message):
                    battle.Battle(self.runner).stamina_farm({"first_clear": enabled})
        with self.frames("cost50 low low"):
            with self.assertRaisesRegex(SkipTask, "体力不足以挑战 2-3"):
                battle.Battle(self.runner)._start_stage("2-3", {})

    def test_bonus_reloads_ambiguous_map_and_uses_new_coordinates_after_battle(self):
        self.pages["ambiguous"] = self.pages["map"] + [["BONUS", 380, 385]]
        self.pages["moved"] = [["BONUS", 440, 300], ["2/2", 760, 818]]
        game = battle.Battle(self.runner)
        with self.frames("home home normal normal picker activity ambiguous map bonus "
                         "normal normal moved bonus low low"), patch.object(game, "_start_stage") as start:
            result = game.stamina_farm({"first_clear": False, "max_runs": 0})
        self.assertEqual(result["runs"], 2)
        self.assertEqual(start.call_count, 2)
        self.assertEqual(self.taps()[-2:], [[1493, 809], [576, 492]])

    def test_bonus_reuse_is_limited_to_first_entry(self):
        self.pages["moved"] = [["BONUS", 440, 300], ["2/2", 760, 818]]
        game = battle.Battle(self.runner)
        with self.frames("home home normal normal picker activity map bonus normal normal moved bonus"), \
                patch.object(game, "_start_stage"):
            result = game.stamina_farm({"first_clear": False, "max_runs": 2})
        self.assertEqual(result["runs"], 2)
        self.assertEqual(self.taps()[-2:], [[1493, 809], [576, 492]])

    def test_repeat_bonus_locates_new_icon_on_balance_frame_and_preselects_coupon(self):
        self.pages["high"] = [["体力200/205", 307, 96]]
        self.pages["high_price"] = self.pages["high"] + self.pages["cost100"] + self.pages["assist"]
        self.pages["first"] = self.pages["bonus"] + self.pages["high_price"]
        self.pages["moved"] = self.pages["home"] + [["BONUS", 440, 300], ["2/2", 760, 818]] + self.pages["normal"]
        self.pages["next"] = self.pages["bonus"] + self.pages["double"] + self.pages["cost50"]
        events = []
        with self.frames("home home high high picker activity map first high_price start hud settled "
                         "home moved moved next normal normal_cost100 start hud settled home home"), \
                battle.timings.observe(lambda name, **fields: events.append(fields)):
            result = battle.Battle(self.runner).stamina_farm({"first_clear": False, "max_runs": 2})
        self.assertEqual(result["runs"], 2)
        self.assertEqual(self.trace.count(["frame", "moved"]), 2)
        self.assertIn([576, 492], self.taps())
        self.assertEqual(self.taps().count([1650, 816]), 1)
        self.assertEqual([e["preselected"] for e in events if e.get("resource") == "bonus_cost"], [False, True])
        self.assertEqual(sum(e.get("kind") == "bonus_map_reused" for e in events), 1)

    def test_single_screen_expedition_checks_for_dispatch_after_rewind(self):
        self.pages["empty"] = [["已接取的探险数0/10", 320, 184]]
        with self.frames("tabs empty empty empty empty"):
            result = expeditions.Expeditions(self.runner).expeditions({})
        self.assertEqual(result, {"claimed": 0, "dispatched": 0})
        self.assertEqual(sum(e[0] == "swipe" for e in self.trace), 3)
        with self.frames("tabs empty empty empty dispatch team team full full"):
            result = expeditions.Expeditions(self.runner).expeditions({})
        self.assertEqual(result["dispatched"], 1)
        with self.frames("tabs empty empty empty transition"):
            with self.assertRaises(NavigationError):
                expeditions.Expeditions(self.runner).expeditions({})

    def scan_expeditions(self, frames, movements):
        game = expeditions.Expeditions(self.runner)
        scroll = game._scroll_expeditions
        motion = iter(movements)

        def move(*args, **kwargs):
            scroll(*args, **kwargs)
            return next(motion)

        with self.frames(frames), patch.object(game, "_scroll_expeditions", side_effect=move):
            return game.expeditions({})

    def test_multi_page_rewind_keeps_dispatch_on_second_screen(self):
        self.pages["empty"] = [["已接取的探险数0/10", 320, 184]]
        result = self.scan_expeditions("tabs empty empty empty empty empty empty dispatch team team full full",
                                       [True, False, False, True, False, True])
        self.assertEqual(result["dispatched"], 1)
        self.assertEqual(self.runner.details["expedition_dispatch"]["verification"], "count_increased")

    def dispatch_sequence(self, names):
        for sent in range(len(names) + 1):
            order = names[sent:] + names[:sent]
            for label, offset in (("top", 0), ("end", len(names) - 2)):
                hits = [[f"已接取的探险数{len(names)}/10", 320, 184]]
                for i, name in enumerate(order[offset:offset + 2]):
                    y = 300 + 215 * i
                    hits.append([name, 381, y])
                    if name in names[:sent]:
                        hits.append(["剩余时间00:59:59", 691, y + 113])
                    else:
                        hits += [["需要时间01:00:00", 1040, y], ["点击选择使魔", 1190, y + 113]]
                self.pages[f"{label}{sent}"] = hits
        sequence = "tabs top0 end0 end0 end0 top0 top0"
        movements = [True, False, False, True, False]
        for sent in range(1, len(names) + 1):
            sequence += f" team team top{sent} top{sent} end{sent}"
            movements.append(True)
            if sent < len(names):
                sequence += f" top{sent} top{sent}"
                movements += [True, False]
        return sequence, movements

    def test_four_dispatches_finish_on_last_verified_timer(self):
        sequence, movements = self.dispatch_sequence(["远征一", "远征二", "远征三", "远征四"])
        result = self.scan_expeditions(sequence, movements)
        self.assertEqual(result, {"claimed": 0, "dispatched": 4})
        self.assertEqual(sum(e[0] == "swipe" for e in self.trace), 15)
        self.assertTrue(self.runner.details["expedition_dispatch"]["all_running"])
        self.assertEqual(self.runner.details["expedition_dispatch"]["verification"], "target_timer")
        self.assertEqual(self.runner.details["expedition_dispatch"]["roster"], "initial_scan")

    def test_dispatch_after_claims_uses_only_post_claim_roster(self):
        self.pages["received"] = [["获得奖励", 700, 240]]
        for claimed, teams in ((1, 3), (3, 4)):
            self.trace.clear()
            sequence, movements = self.dispatch_sequence(["远征一", "远征二", "远征三", "远征四"][:teams])
            prefix = "tabs"
            for count in range(teams + claimed, teams, -1):
                self.pages[f"pickup{count}"] = [[f"已接取的探险数{count}/10", 320, 184], ["点击领取奖励", 1190, 413]]
                prefix += f" pickup{count} received"
            if teams == 3:
                self.pages["unclear"] = self.pages["top0"][:-1]
                sequence = sequence.replace("top0", "unclear", 1)
            with self.subTest(claimed=claimed, teams=teams):
                result = self.scan_expeditions(sequence.replace("tabs", prefix), movements)
                self.assertEqual(result, {"claimed": claimed, "dispatched": teams})
                self.assertTrue(self.runner.details["expedition_dispatch"]["all_running"])
                self.assertEqual(sum(e[0] == "swipe" for e in self.trace), 3 * teams + 3)

    def test_changed_count_after_claim_keeps_full_dispatch_scan(self):
        sequence, movements = self.dispatch_sequence(["远征一", "远征二", "远征三"])
        self.pages["pickup"][0][0] = "已接取的探险数4/10"
        self.pages["received"] = [["获得奖励", 700, 240]]
        self.pages["changed"] = [["已接取的探险数2/10", 320, 184]] + self.pages["end0"][1:]
        sequence = sequence.replace("tabs", "tabs pickup received").replace("end0", "changed", 1)
        result = self.scan_expeditions(sequence + " top3 top3 end3 end3 end3",
                                       movements + [True, False, True, False, False])
        self.assertEqual(result, {"claimed": 1, "dispatched": 3})
        self.assertNotIn("all_running", self.runner.details["expedition_dispatch"])
        self.assertEqual(sum(e[0] == "swipe" for e in self.trace), 17)

    def test_unclear_scan_rebuilds_roster_only_from_verified_dispatches_and_fresh_timers(self):
        for case in ("clipped", "missing_titles", "missing_timer", "unexpected", "button", "duplicate"):
            self.trace.clear()
            sequence, movements = self.dispatch_sequence(["远征一", "远征二", "远征三"])
            self.pages["unclear"] = self.pages["top0"][:-1]
            sequence = sequence.replace("top0", "unclear", 1)
            if case == "missing_titles":
                self.pages["unclear"] = self.pages["top0"][:1]
            elif case == "missing_timer":
                self.pages["top3"] = self.pages["top3"][:1] + self.pages["top3"][3:]
            elif case == "unexpected":
                self.pages["end0"] += [["远征四", 381, 760]]
            elif case == "button":
                self.pages["top3"] += [["点击选择使魔", 1190, 750]]
            elif case == "duplicate":
                self.pages["end0"] += [["远征二", 381, 760]]
            fast = case in ("clipped", "missing_titles")
            if not fast:
                # 最后一队倒计时已核实，但名单不完整：回顶并重扫派遣按钮。
                self.pages["clear"] = self.pages["end3"]
                sequence += " clear clear clear clear clear"
                movements += [True, False, True, False, False]
            with self.subTest(case=case):
                result = self.scan_expeditions(sequence, movements)
                self.assertEqual(result, {"claimed": 0, "dispatched": 3})
                evidence = self.runner.details["expedition_dispatch"]
                self.assertEqual(evidence["verification"], "target_timer")
                self.assertEqual(evidence.get("all_running", False), fast)
                self.assertEqual(evidence.get("roster"), "verified_dispatches" if fast else None)
                self.assertEqual(sum(e[0] == "swipe" for e in self.trace), 12 if fast else 17)

    def test_incomplete_or_changed_list_still_rewinds_after_matching_timer(self):
        self.pages["second"] = [self.pages["timer"][0], ["远征二", 381, 300],
                                ["剩余时间00:40:00", 691, 413]]
        self.pages["new"] = [self.pages["timer"][0], ["远征三", 381, 300],
                             ["剩余时间00:40:00", 691, 413]]
        self.pages["duplicate"] = self.pages["second"] + [["远征二", 381, 600], ["剩余时间00:20:00", 691, 713]]
        self.pages["more"] = self.pages["second"] + [["点击选择使魔", 1190, 615]]
        self.pages["expired"] = self.pages["second"][:2] + [["剩余时间00:00:00", 691, 413]]
        self.pages["dispatch_header"] = self.pages["timer"][:1]
        for other in ("new", "duplicate", "more", "expired", "dispatch_header"):
            self.trace.clear()
            with self.subTest(other=other):
                result = self.scan_expeditions(
                    f"tabs dispatch second second second dispatch dispatch team team {other} {other} timer full",
                    [True, False, False, True, False, True, False])
                self.assertEqual(result["dispatched"], 1)
                self.assertNotIn("all_running", self.runner.details["expedition_dispatch"])
                self.assertEqual(self.trace.count(["frame", "full"]), 1)

    def test_dispatch_checks_buttons_missing_from_full_screen_ocr(self):
        self.pages["single"] = [["已接取的探险数1/10", 320, 184]] + self.pages["dispatch"][1:]
        self.pages["started"] = self.pages["single"][:1] + self.pages["timer"][1:]
        game = expeditions.Expeditions(self.runner)
        region = game._region

        def cropped(frame, box, score):
            if frame.label == "started":
                return [navigation.Hit("点击选择使魔", 0.99, 1190, 615, 80, 24)]
            return region(frame, box, score)

        with self.frames("tabs single single single single team team started started full"), \
                patch.object(game, "_region", side_effect=cropped):
            self.assertEqual(game.expeditions({})["dispatched"], 1)
        self.assertNotIn("all_running", self.runner.details["expedition_dispatch"])
        self.assertEqual(self.trace.count(["frame", "full"]), 1)

    def test_running_expeditions_skip_only_a_confirmed_second_pass(self):
        game = expeditions.Expeditions(self.runner)
        self.pages["other_timer"] = [self.pages["timer"][0], ["远征二", 381, 300],
                                     ["剩余时间00:40:00", 691, 413]]
        result = self.scan_expeditions("tabs timer other_timer other_timer other_timer timer timer",
                                       [True, False, False, True, False])
        self.assertEqual(result, {"claimed": 0, "dispatched": 0})
        self.assertEqual([e[2] for e in self.trace if e[0] == "swipe"], [924, 924, 924, 360, 360])
        with self.frames("tabs timer timer timer dispatch team team full full"):
            result = game.expeditions({})
        self.assertEqual(result["dispatched"], 1)

    def test_clipped_expedition_requires_a_matching_timer_on_the_next_page(self):
        self.pages["edge"] = self.pages["timer"] + [["远征二", 381, 780]]
        self.pages["other"] = [self.pages["timer"][0], ["远征二", 381, 300], ["剩余时间00:42:00", 691, 413]]
        self.pages["unclear"] = self.pages["timer"] + [["远征二", 381, 510]]
        self.pages["pending"] = self.pages["other"] + [["点击选择使魔", 1180, 620]]
        for top, below, again in (("edge", "other", False), ("edge", "timer", True),
                                  ("unclear", "other", True), ("edge", "pending", True)):
            self.trace.clear()
            movement = [True, False, False, True, False]
            sequence = f"tabs {top} {below} {below} {below} {top} {top}"
            if again:
                movement += [True, False, False]
                sequence += " timer timer timer"
            with self.subTest(top=top, below=below):
                result = self.scan_expeditions(sequence, movement)
                self.assertEqual(result, {"claimed": 0, "dispatched": 0})
                self.assertEqual(sum(e[0] == "swipe" for e in self.trace), len(movement))

    def test_chapter_home_requires_both_landmarks_for_dim_template(self):
        self.pages["chapter"] = [["章节进度", 1372, 140], ["章节任务", 1400, 802]]
        game = battle.Battle(self.runner)
        with self.frames("chapter picker"), patch.object(game, "_asset") as asset:
            def match(frame, name, region, threshold=0.94):
                if name == "navigation_home.png" and threshold <= 0.77:
                    return 191, 64, 0.77
            asset.side_effect = match
            game._open_activities()
            self.assertIsNone(game._chapter_home(None, [navigation.Hit("章节进度", 1, 1372, 140, 80, 20)]))
        self.assertEqual(self.taps(), [[1146, 84], [229, 77], [144, 404]])

    def test_social_entries_reuse_home_and_return_frames(self):
        self.pages["home"] += self.pages["social"]
        self.pages["mail"] += self.pages["home"]
        self.pages["joined"] += self.pages["home"]
        with self.frames("home home messages mail mail_receipt mail mail mail mail home"):
            self.assertTrue(rewards.Rewards(self.runner).claim_mail({})["claimed"])
        with self.frames("home guild_link contribution guild_ack joined home"):
            self.assertTrue(rewards.Rewards(self.runner).claim_guild_daily({})["claimed"])
        with self.frames("home shop resonance twice free once"):
            rewards.Rewards(self.runner).refresh_resonance({})
        self.assertEqual(self.trace.count(["frame", "home"]), 6)
        self.assertEqual(self.waits.count(1.8), 3)

    def test_guild_rechecks_transition_once_before_reopening_social(self):
        self.pages["home"] += self.pages["social"]
        self.pages["joined"] += self.pages["home"]
        for transition, count in (("home", 1), ("home home guild_link", 2)):
            self.trace.clear()
            self.runner.home_confirmed = False
            with self.subTest(transition=transition), self.frames(
                    f"home home guild_link {transition} contribution guild_ack joined home"):
                result = rewards.Rewards(self.runner).claim_guild_daily({})
                self.assertTrue(result["claimed"])
                self.assertEqual(self.taps().count([1620, 120]), count)
                self.assertEqual(self.taps().count([966, 366]), count)
                self.assertEqual(self.taps().count([864, 740]), 1)

    def test_confirmed_home_is_invalidated_by_input_and_rechecks_task_panel(self):
        game = navigation.Navigation(self.runner)
        with self.frames("home home home home home home"):
            game._home()
            self.runner.key(4)
            game._home()
            with patch.dict(self.pages, home=self.pages["home"] + self.pages["tabs"]):
                panel = game._page()
            game._home(panel)
        self.assertEqual(self.waits.count(1.8), 3)

    def test_early_home_check_waits_for_panel_before_another_tap(self):
        self.pages["panel"] = self.pages["home"] + self.pages["tabs"]
        for sequence, waits, taps in (("panel home", [1.8], 1),
                                      ("panel panel home", [1.8, 0.7], 1),
                                      ("panel panel panel home", [1.8, 0.7, 2.5], 2)):
            self.trace.clear()
            self.waits.clear()
            with self.subTest(sequence=sequence), self.frames(sequence):
                frame, _ = navigation.Navigation(self.runner)._home()
                self.assertEqual(frame.label, "home")
                self.assertEqual(self.waits, waits)
                self.assertEqual(len(self.taps()), taps)

    def test_signin_home_survives_popup_check_but_not_popup_input(self):
        game = rewards.Rewards(self.runner)
        with self.frames("home home home home home home"):
            game.claim_login_rewards({})
            game.dismiss_login_popups({})
            game._home()
        self.assertEqual(self.taps(), [])
        self.assertEqual(self.trace.count(["frame", "home"]), 6)
        with self.frames("promo home home home home"):
            game.dismiss_login_popups({})
            game._home()
        self.assertEqual(self.waits.count(1.8), 1)

    def test_open_task_panel_reuses_first_observation_but_not_after_input(self):
        with self.frames("dialog home home tabs daily receipt daily daily"):
            rewards.Rewards(self.runner).claim_presence({})
        self.assertEqual(self.trace.count(["frame", "dialog"]), 1)
        self.assertEqual(self.trace.count(["frame", "home"]), 2)

    def test_positive_score_reused_and_zero_rechecked(self):
        self.pages["cleared"] = [["2-1", 840, 161], ["最高得分100", 818, 211]]
        with self.frames("clears score11 clears score21 cleared"):
            game = battle.Battle(self.runner)
            self.assertFalse(game._first_clear_stage("1-1", {}))
            self.assertFalse(game._first_clear_stage("2-1", {}))
        self.assertEqual(self.taps().count([84, 202]), 2)

    def test_optional_stage_reuses_position_and_waits_only_after_actual_clear(self):
        self.pages["second"] = self.pages["map"] + [["2-2", 480, 430]]
        self.pages["cleared22"] = [["2-2", 840, 161], ["最高得分100", 818, 211]]
        game = battle.Battle(self.runner)
        with self.frames("clears score21 score21 second cleared22 map map"), \
                patch.object(game, "_start_stage") as start:
            cleared = game._first_clear_stage("2-1", {})
            self.assertTrue(cleared)
            hit = game._optional_stage("2-2", after_clear=cleared)
            self.assertIsNotNone(hit)
            cleared = game._first_clear_stage("2-2", {}, hit)
            self.assertFalse(cleared)
            self.assertIsNone(game._optional_stage("2-3", after_clear=cleared))
        start.assert_called_once_with("2-1", {})
        self.assertEqual(self.waits.count(2.0), 1)
        self.assertEqual(self.trace.count(["frame", "second"]), 1)
        self.assertEqual(self.trace.count(["frame", "map"]), 2)

    def test_optional_stage_uses_consistent_numbers_when_page_is_obscured(self):
        self.pages["covered"] = [["2-1", 600, 480], ["2-2", 940, 200], ["2-3", 1270, 473],
                                 ["BONUS", 220, 310], ["212", 760, 818]]
        self.pages["cleared23"] = [["2-3", 840, 161], ["最高得分100", 818, 211]]
        game = battle.Battle(self.runner)
        with self.frames("covered cleared23 covered covered"), patch.object(battle, "map_page", return_value=None):
            hit = game._optional_stage("2-3", after_clear=True)
            self.assertEqual(hit.text, "2-3")
            self.assertFalse(game._first_clear_stage("2-3", {}, hit))
            self.assertIsNone(game._optional_stage("2-4", after_clear=False))
        self.assertEqual(self.trace.count(["frame", "covered"]), 3)
        self.assertEqual(self.taps(), [[1572, 700], [84, 202]])

    def test_optional_stage_rejects_ambiguous_numbers_and_conflicting_page(self):
        self.pages["single"] = [["2-3", 1270, 473], ["BONUS", 220, 310]]
        self.pages["second"] = self.pages["single"] + [["2-2", 940, 200]]
        self.pages["mixed"] = self.pages["second"] + [["1-1", 600, 480]]
        self.pages["duplicate"] = self.pages["second"] + [["2-3", 600, 480]]
        with self.frames("single mixed duplicate second second"), \
                patch.object(battle, "map_page", side_effect=[None, None, None, (1, 2), (1, 2)]):
            with self.assertRaisesRegex(RuntimeError, "未确认第二页地图"):
                battle.Battle(self.runner)._optional_stage("2-3", after_clear=False)
        self.assertEqual(self.taps(), [])

    def test_bonus_reads_price_on_each_confirming_stamina_frame(self):
        self.pages["single"] = self.pages["normal"] + self.pages["cost50"]
        self.pages["double_cost"] = self.pages["normal"] + self.pages["cost100"]
        with self.frames("normal single normal double_cost"):
            battle.Battle(self.runner)._prepare_bonus()
        self.assertEqual(len(self.taps()), 1)
        with self.frames("normal single normal single"):
            with self.assertRaisesRegex(RuntimeError, "详情页消耗无法确认"):
                battle.Battle(self.runner)._prepare_bonus()

    def test_bonus_reuses_detail_only_when_new_balance_and_price_match(self):
        game = battle.Battle(self.runner)
        for cost in ("fifty_cost50", "normal_cost100"):
            self.trace.clear()
            self.pages["detail"] = self.pages["bonus"] + self.pages[cost]
            with self.subTest(cost=cost), self.frames(f"detail {cost} start hud settled home home"):
                game._run_bonus({}, navigation.Hit("BONUS", 1, 1200, 564, 80, 24))
                self.assertEqual(self.trace.count(["frame", cost]), 1)
                self.assertEqual(sum(event[0] == "stamina" for event in self.trace), 2)
                self.assertEqual(self.trace.count(["ocr", list(battle.BONUS_COST_BOX), 0.75]), 2)
                self.assertNotIn([1650, 816], self.taps())
                self.assertEqual(self.taps().count([1187, 1019]), 1)

    def test_bonus_toggle_and_unreadable_first_price_need_fresh_confirmations(self):
        game = battle.Battle(self.runner)
        for first, second, switches in (("normal_cost50", "normal_cost50", 1),
                                        ("normal", "normal_cost100", 0),
                                        ("normal_cost50", "normal_cost100", 0)):
            self.trace.clear()
            with self.subTest(first=first, second=second), self.frames(f"{first} {second} normal normal_cost50"):
                with self.assertRaisesRegex(RuntimeError, "详情页消耗无法确认"):
                    game._prepare_bonus(initial=game._screen())
                self.assertEqual(self.taps(), [[1650, 816]] * switches)
                self.assertEqual(sum(event[0] == "stamina" for event in self.trace), 4)

    def test_preselected_coupon_never_spends_on_unverified_or_low_balance(self):
        self.pages["detail"] = self.pages["bonus"] + self.pages["double"] + self.pages["cost50"]
        for frames, error, message in (("normal normal_cost50", RuntimeError, "消耗无法确认"),
                                       ("normal double low low", SkipTask, "不足 50"),
                                       ("double " * 20, RuntimeError, "无法连续确认普通体力")):
            self.trace.clear()
            with self.subTest(frames=frames), self.frames("detail " + frames):
                game = battle.Battle(self.runner)
                game._screen()
                with self.assertRaisesRegex(error, message):
                    game._start_stage("BONUS", {}, map_balance=100)
                self.assertEqual(self.taps(), [[1650, 816]])

    def test_new_balance_below_coupon_threshold_switches_back_and_rechecks(self):
        self.pages["ninety"] = [["体力99/205", 307, 96]]
        self.pages["on"] = self.pages["ninety"] + self.pages["cost100"]
        self.pages["off"] = self.pages["ninety"] + self.pages["cost50"]
        game = battle.Battle(self.runner)
        with self.frames("cost50 ninety on ninety off"):
            game._prepare_bonus(initial=game._screen(), map_balance=100)
        self.assertEqual(self.taps(), [[1650, 816], [1650, 816]])
        self.assertEqual(sum(e[0] == "stamina" for e in self.trace), 4)

    def test_stamina_rotation_requires_adjacent_matches_and_reports_display(self):
        events = []
        with self.frames("normal double normal transition normal normal"), \
                battle.timings.observe(lambda name, **fields: events.append(fields)):
            self.assertEqual(battle.Battle(self.runner)._confirmed_stamina(), 100)
        self.assertEqual([e["display"] for e in events],
                         ["ordinary", "double", "ordinary", "unreadable", "ordinary", "ordinary"])
        self.assertEqual([e["confirmed"] for e in events], [False] * 5 + [True])

    def test_ordinary_stamina_counts_screenshot_time_toward_sample_interval(self):
        for elapsed, expected in ((0.1, 0.3), (0.53, 0.0)):
            self.waits.clear()
            with self.subTest(elapsed=elapsed), self.frames("normal normal"), patch.object(battle, "time") as clock:
                clock.monotonic.side_effect = [0, elapsed, max(0.4, elapsed)]
                self.assertEqual(battle.Battle(self.runner)._confirmed_stamina(), 100)
                self.assertAlmostEqual(sum(self.waits), expected)

    def test_home_and_settlement_hud_need_one_new_matching_frame_each(self):
        self.pages["home"] += self.pages["fifty"]
        self.pages["returned"] = [["首页", 800, 90], ["战斗", 935, 90]] + self.pages["low"]
        self.pages["price"] = self.pages["fifty"] + self.pages["cost50"] + self.pages["assist"]
        with self.frames("home home fifty picker activity map bonus fifty price fifty price start "
                         "hud settled returned returned low"):
            result = battle.Battle(self.runner).stamina_farm({"first_clear": False})
        self.assertEqual((result["runs"], result["final_stamina"]), (1, 49))
        self.assertEqual(self.trace.count(["frame", "fifty"]), 3)
        self.assertEqual(self.trace.count(["frame", "low"]), 1)
        self.assertEqual(self.trace.count(["frame", "price"]), 2)

    def test_changed_hud_after_home_requires_two_new_matches(self):
        self.pages["home"] += self.pages["low"]
        with self.frames("home home fifty fifty"):
            self.assertEqual(battle.Battle(self.runner)._entry_balance(50), 50)
        self.assertEqual(self.trace.count(["frame", "fifty"]), 2)

    def test_late_settlement_interrupts_wait_and_confirms_only_once(self):
        with self.frames("hud " * 6 + "settled settled home home"), patch.object(battle, "time") as clock:
            clock.monotonic.side_effect = lambda: sum(self.waits)
            battle.Battle(self.runner)._combat({"combat": {"mode": "buttons", "weapons": {}}})
        self.assertEqual(self.waits[:7], [6.5] * 5 + [3.25, 1.0])
        self.assertEqual(len(self.taps()), 1)
        self.assertEqual(self.trace.count(["frame", "home"]), 2)

    def test_loading_after_combat_waits_for_result_without_extra_input(self):
        with self.frames("hud " + "transition " * 18 + "settled settled home home"), \
                patch.object(battle, "time") as clock:
            clock.monotonic.side_effect = lambda: sum(self.waits)
            battle.Battle(self.runner)._combat({"combat": {"mode": "buttons", "weapons": {}}})
        self.assertEqual(len(self.taps()), 1)
        self.assertEqual(self.trace.count(["frame", "home"]), 2)
        self.assertEqual(self.waits[:19], [6.5] + [0.6] * 18)

    def test_hud_recovery_starts_a_new_window_and_resumes_input(self):
        sequence = ("hud " + "transition " * 12) * 2 + "settled home home"
        with self.frames(sequence), patch.object(battle, "time") as clock:
            clock.monotonic.side_effect = lambda: sum(self.waits)
            battle.Battle(self.runner)._combat({"combat": {"mode": "buttons"}})
        self.assertEqual(len(self.taps()), 3)
        self.assertEqual(self.taps()[0], self.taps()[1])
        self.assertNotEqual(self.taps()[1], self.taps()[2])

    def test_missing_hud_times_out_without_confirming_or_restarting(self):
        with self.frames("hud " + "transition " * 24), patch.object(battle, "time") as clock:
            clock.monotonic.side_effect = lambda: sum(self.waits)
            with self.assertRaisesRegex(RuntimeError, "未等到结算"):
                battle.Battle(self.runner)._combat({"combat": {"mode": "buttons", "weapons": {}}})
        self.assertAlmostEqual(sum(self.waits), 6.5 + 12)
        self.assertEqual(self.taps(), [])

    def test_transition_does_not_ignore_interruption_or_defeat(self):
        for label, message in (("游戏暂停", "暂停"), ("战斗失败", "战斗失败")):
            self.pages["interrupt"] = [[label, 740, 410]]
            with self.subTest(label=label), self.frames("hud transition interrupt"):
                with self.assertRaisesRegex(RuntimeError, message):
                    battle.Battle(self.runner)._combat({"combat": {"mode": "buttons", "weapons": {}}})
        self.assertEqual(self.taps(), [])
