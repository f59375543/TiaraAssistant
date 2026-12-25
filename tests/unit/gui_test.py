import unittest
import json
import subprocess
import sys
import tempfile
import tkinter as tk
from pathlib import Path
from types import SimpleNamespace
from tkinter import ttk
from unittest.mock import patch
import tiara

from tiara.__main__ import application_root, build_parser, instance, main
from tiara.config import STEP_TYPES, default_config, load_config, save_config
from tiara.execution.runner import ExecutionRunner
from tiara.ui.gui import TiaraGui, task_event
from tiara.ui.editor import combat_fields, dumps, edit_task, new_step, task_dialog
from tiara.ui.results import report_day


def widgets(parent, kind):
    for child in parent.winfo_children():
        if isinstance(child, kind):
            yield child
        yield from widgets(child, kind)


class GuiTest(unittest.TestCase):
    def hidden_root(self):
        root = tk.Tk()
        root.withdraw()
        def destroy():
            root.update_idletasks()
            for callback in root.tk.call("after", "info"):
                root.after_cancel(callback)
            root.destroy()
        self.addCleanup(destroy)
        return root

    def make_app(self):
        root = self.hidden_root()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        cfg = default_config()
        cfg["runtime"].update(close_tool_after_run=False, run_dir="logs")
        cfg["tasks"][1]["frequency"] = "once_per_day"
        for task in cfg["tasks"][:2]:
            task["steps"] = [dict(type="sleep", seconds=0)]
        save_config(Path(folder.name) / "config.json", cfg)
        app = TiaraGui(root, cfg, folder.name)
        capture = patch.object(app, "capture")
        capture.start()
        self.addCleanup(capture.stop)
        return app

    def submit_tap(self, app):
        app.mode.set("tap")
        app.frame = b"", "offline", SimpleNamespace(size=(1600, 900))
        app.drag = (0.2, 0.5)
        with patch.object(app, "point", return_value=app.drag), patch.object(app, "background") as work:
            app.release(None)
        return work.call_args.args[1]

    def test_tap_draft_keeps_original_target_until_explicit_save(self):
        app = self.make_app()
        original = app.path.read_bytes()
        app.record.set(True)
        app.task_tree.selection_set("launch")
        done = self.submit_tap(app)
        app.task_tree.selection_set("signin")
        done(None)
        self.assertEqual(original, app.path.read_bytes())
        self.assertEqual(app.config["tasks"][0]["steps"], [dict(type="sleep", seconds=0)])
        app.save_recording()
        tasks = load_config(app.path)["tasks"]
        self.assertEqual(tasks[0]["steps"][-1], dict(type="tap", x=0.2, y=0.5, wait=0.5))
        self.assertEqual(tasks[1]["steps"], [dict(type="sleep", seconds=0)])

    def test_recording_toggle_is_sampled_before_submission(self):
        app = self.make_app()
        original = app.path.read_bytes()
        done = self.submit_tap(app)
        app.record.set(True)
        done(None)
        self.assertEqual(original, app.path.read_bytes())
        done = self.submit_tap(app)
        app.record.set(False)
        done(None)
        self.assertEqual(original, app.path.read_bytes())
        app.save_recording()
        self.assertEqual(len(load_config(app.path)["tasks"][0]["steps"]), 2)

    def test_discard_and_save_recordings_after_reordering(self):
        app = self.make_app()
        original = app.path.read_bytes()
        app.record.set(True)
        self.submit_tap(app)(None)
        app.discard_recording()
        self.assertEqual(original, app.path.read_bytes())
        for key in ("launch", "launch", "signin"):
            app.task_tree.selection_set(key)
            self.submit_tap(app)(None)
        app.move(-1)
        self.assertEqual([len(t["steps"]) for t in load_config(app.path)["tasks"][:2]], [1, 1])
        app.save_recording()
        app.save_recording()
        self.assertEqual([(t["id"], len(t["steps"])) for t in load_config(app.path)["tasks"][:2]],
                         [("signin", 2), ("launch", 3)])

    def test_selected_run_preserves_other_daily_statuses(self):
        app = self.make_app()
        app.session = runner = ExecutionRunner(app.config, app.base, log=lambda _: None)
        runner._mark_done("signin", runner.today)
        app.refresh()
        self.assertEqual(app.task_tree.set("signin", "state"), "已完成")
        with patch("tiara.execution.runner.AdbDevice") as device:
            device.return_value.size.return_value = (1600, 900)
            device.return_value.serial = device.return_value.package = "offline"
            device.return_value.owns_live_emulator.return_value = False
            result = runner.run(task_ids=["launch"], force=True)
            app.finished(result)
        self.assertEqual(result["not_run"][0]["status"], "not_selected")
        self.assertEqual(app.task_tree.set("launch", "state"), "已完成")
        self.assertEqual(app.task_tree.set("signin", "state"), "已完成")
        self.assertEqual(app.task_tree.set("festival_event", "state"), "未启用")
        self.assertEqual(app.today_tasks["signin"].status, "success")
        self.assertEqual(app.today_tasks["launch"].plan, "每次运行")
        self.assertEqual(len(app.reports), 1)
        app.reload()
        self.assertEqual(app.today_tasks["launch"].status, "success")

    def test_today_run_requires_a_visible_selection_and_idle_app(self):
        app = self.make_app()
        table, button = app.today_table, app.run_selected_button
        with patch.object(app, "run") as run:
            self.assertEqual(app.selected()["id"], "launch")
            self.assertTrue(button.instate(["disabled"]))
            button.invoke()
            table.tree.selection_set("1")
            app.root.update()
            self.assertTrue(button.instate(["!disabled"]))
            app._set_busy(True)
            table.tree.selection_set("0")
            app.root.update()
            self.assertTrue(button.instate(["disabled"]))
            button.invoke()
            app._set_busy(False)
            self.assertTrue(button.instate(["!disabled"]))
            table.buttons["not_run"].invoke()
            button.invoke()
            app.root.update()
            self.assertFalse(table.tree.selection())
            self.assertTrue(button.instate(["disabled"]))
            run.assert_not_called()
            table.tree.selection_set("1")
            app.root.update()
            button.invoke()
            run.assert_called_once_with(["signin"])

    def test_today_button_runs_only_the_filtered_duplicate_by_id(self):
        app = self.make_app()
        first, second = "stamina_farm_after_presence", "stamina_farm_after_presence_2"
        tasks = app.config["tasks"]
        original = next(task for task in tasks if task["id"] == first)
        tasks.insert(16, dict(original, id=second, steps=[dict(type="sleep", seconds=0)]))
        save_config(app.path, app.config)
        app.logs.mkdir(exist_ok=True)
        report = dict(status="success", finished_at=app.day.get() + "T01:00:00", execution_day=app.day.get(),
                      tasks=[dict(id=first, status="success"), dict(id=second, status="skipped")])
        (app.logs / "run_0.json").write_text(dumps(report), encoding="utf-8")
        app.reload()
        table = app.today_table
        table.buttons["skipped"].invoke()
        target, = table.tree.get_children()
        table.tree.selection_set(target)
        app.root.update()
        self.assertEqual(app.today_hint.cget("text"), "已选第 17 项")
        app.task_tree.selection_set(first)
        with patch("tiara.execution.runner.AdbDevice") as device, patch.object(app, "background") as work:
            device.return_value.size.return_value = (1600, 900)
            device.return_value.serial = device.return_value.package = "offline"
            device.return_value.owns_live_emulator.return_value = False
            app.run_selected_button.invoke()
            work.assert_called_once()
            action, done = work.call_args.args
            app.events.put(("done", (done, action())))
            app._poll_events()
        result = app.reports[0]
        self.assertEqual(result["mode"], "selected")
        self.assertEqual(result["selected_task_ids"], [second])
        self.assertEqual([row["task_id"] for row in result["tasks"]], [second])
        self.assertTrue(all(row["status"] == "not_selected" for row in result["not_run"]))
        self.assertEqual(app.today_tasks[first].status, "success")
        self.assertEqual(app.today_tasks[second].status, "success")
        self.assertIn("单项运行", app.latest.cget("text"))
        self.assertTrue(app.run_selected_button.instate(["disabled"]))

    def test_today_button_explains_daily_limits_and_allows_repeatable_tasks(self):
        app = self.make_app()
        runner = ExecutionRunner(app.config, app.base)
        runner._mark_done("launch", runner.today)
        runner._claim_attempt("signin", runner.today)
        with patch.object(app, "run") as run:
            for reason in ("今日已尝试", "今日已完成"):
                app.refresh()
                app.today_table.tree.selection_set("1")
                app.root.update()
                self.assertEqual(app.today_hint.cget("text"), reason)
                self.assertTrue(app.run_selected_button.instate(["disabled"]))
                app.run_selected_button.invoke()
                runner._mark_done("signin", runner.today)
            run.assert_not_called()
            app.today_table.tree.selection_set("0")
            app.root.update()
            app.run_selected_button.invoke()
            run.assert_called_once_with(["launch"])

    def test_home_combines_actual_results_by_id_and_history_keeps_each_run(self):
        app = self.make_app()
        app.logs.mkdir(exist_ok=True)
        day = app.day.get()
        one, two = "stamina_farm_after_presence", "stamina_farm_after_presence_2"
        tasks = app.config["tasks"]
        tasks.insert(16, dict(next(task for task in tasks if task["id"] == one), id=two))
        save_config(app.path, app.config)
        morning = dict(status="success", finished_at=day + "T08:27:28", tasks=[
            dict(id="signin", status="success", message="完成", details={"claim_login_rewards": {"claimed": 1}}),
            dict(id=one, status="success", message="完成一次"),
            dict(id=two, status="success", message="完成一次")])
        evening = dict(status="success", finished_at=day + "T18:46:08", execution_day=day, tasks=[
            dict(task_id=one, name="刷 BONUS", task_index=14, status="success", message="完成两次"),
            dict(task_id=two, name="刷 BONUS", task_index=16, status="skipped", message="体力不足",
                 finished_at=day + "T18:46:06.001")],
            not_run=[dict(id="signin", status="completed", reason="今天已完成，自动跳过")])
        stopped = dict(status="cancelled", finished_at=day + "T18:52:35", execution_day=day, tasks=[],
                       not_run=[dict(id=one, status="not_started", reason="运行已停止")])
        for i, data in enumerate((morning, evening, stopped)):
            (app.logs / f"run_{i}.json").write_text(dumps(data), encoding="utf-8")
        app.reload()
        self.assertIn("执行 0 项", app.latest.cget("text"))
        self.assertEqual(app.today_tasks[one].message, "完成两次")
        self.assertEqual(app.today_tasks[two].status, "skipped")
        self.assertEqual(app.today_tasks[two].time, "18:46:06")
        self.assertEqual(app.today_tasks["signin"].message, "领取登录奖励 1 份")
        view = app.today_table
        view.buttons["executed"].invoke()
        self.assertEqual(len(view.tree.get_children()), 3)
        view.buttons["skipped"].invoke()
        self.assertEqual(len(view.tree.get_children()), 1)
        view.tree.selection_set(view.tree.get_children()[0])
        app.root.update()
        self.assertEqual(app.selected()["id"], two)
        self.assertIn("体力不足", view.note.cget("text"))
        app._open_latest()
        self.assertEqual(app.record_table.rows[0].status, "not_run")
        app.record_picker.current(1)
        app._show_record()
        self.assertEqual([r.status for r in app.record_table.rows], ["not_run", "success", "skipped"])
        self.assertEqual(app.record_table.rows[0].message, "今天已完成，自动跳过")
        app.raw_view.set(True)
        app._show_record()
        self.assertEqual(json.loads(app.report.get("1.0", "end")), evening)
        app.move(-1)
        self.assertEqual(app.today_tasks[two].number, 16)
        self.assertEqual(app.today_tasks[two].status, "skipped")

    def test_missing_report_distinguishes_attempt_from_success_and_failure(self):
        app = self.make_app()
        runner = ExecutionRunner(app.config, app.base)
        runner._mark_done("launch", runner.today)
        runner._claim_attempt("signin", runner.today)
        app.refresh()
        self.assertEqual(app.today_tasks["launch"].status, "success")
        self.assertEqual(app.today_tasks["signin"].status, "unknown")
        self.assertEqual(app.today_tasks["festival_event"].status, "not_run")
        self.assertEqual(app.today_tasks["festival_event"].plan, "未启用")
        self.assertEqual(app.reports, [])

    def test_home_reset_clears_results_and_attempts_only_after_confirmation(self):
        app = self.make_app()
        original = app.path.read_bytes()
        runner = ExecutionRunner(app.config, app.base)
        runner._mark_done("signin", runner.today)
        runner._claim_attempt("guild_daily", runner.today)
        app.logs.mkdir(exist_ok=True)
        day = app.day.get()
        older = dict(status="success", finished_at="2000-01-01T12:00:00", tasks=[])
        daily = dict(status="failed", execution_day=day, finished_at=day + "T08:00:00", tasks=[
            dict(id="signin", status="success"), dict(id="guild_daily", status="failed"),
            dict(id="launch", status="skipped")])
        selected = dict(status="cancelled", mode="selected", execution_day=day, finished_at=day + "T09:00:00",
                        tasks=[dict(id="presence", status="cancelled")])
        for i, report in enumerate((older, daily, selected)):
            (app.logs / f"run_{i}.json").write_text(dumps(report), encoding="utf-8")
        app.refresh()
        button = next(b for b in widgets(app.home, ttk.Button) if b.cget("text") == "重置今日任务")
        app.today_table.buttons["executed"].invoke()
        self.assertEqual(len(app.today_table.tree.get_children()), 4)
        with patch("tiara.ui.gui.messagebox.askyesno", side_effect=[False, True]) as confirm, \
                patch("tiara.ui.gui.messagebox.showerror") as error:
            app._set_busy(True)
            self.assertTrue(button.instate(["disabled"]))
            button.invoke()
            confirm.assert_not_called()
            app._set_busy(False)
            button.invoke()
            self.assertEqual(len(app.reports), 3)
            self.assertEqual(app.today_tasks["signin"].status, "success")
            self.assertTrue(runner._attempt_path("guild_daily", runner.today).exists())
            button.invoke()
            error.assert_not_called()
        self.assertEqual(app.today_table.filter, "all")
        self.assertEqual(app.today_title.cget("text"), f"已执行 0 / {len(app.config['tasks'])} 项")
        self.assertFalse(app.today_protected)
        self.assertEqual(app.latest.cget("text"), "今日暂无运行记录")
        app.reload()
        self.assertEqual(app.reports, [older])
        self.assertTrue(all(row.status == "not_run" for row in app.today_tasks.values()))
        self.assertEqual(app.task_tree.set("signin", "state"), "待执行")
        self.assertEqual(app.task_tree.set("guild_daily", "state"), "待执行")
        self.assertEqual(app.task_tree.set("mail", "state"), "未启用")
        self.assertEqual(app.path.read_bytes(), original)

    def test_failure_and_legacy_day_boundary(self):
        app = self.make_app()
        runtime = {"daily_reset_at": "04:00"}
        report = dict(status="failed", started_at="2026-12-15T03:59:59", finished_at="2026-12-15T04:00:02",
                      tasks=[dict(id="launch", status="failed", message="启动超时")])
        self.assertEqual(report_day(report, runtime), "2026-12-14")
        app.logs.mkdir(exist_ok=True)
        report["execution_day"] = "2000-01-01"
        path = app.logs / "run_1.json"
        path.write_text(dumps(report), encoding="utf-8")
        app.refresh()
        self.assertEqual(app.today_tasks["launch"].status, "not_run")
        self.assertEqual(app.record_table.rows[0].status, "failed")
        report["execution_day"] = app.day.get()
        path.write_text(dumps(report), encoding="utf-8")
        app.refresh()
        self.assertEqual(app.today_tasks["launch"].status, "failed")
        self.assertEqual(app.today_tasks["launch"].message, "启动超时")

    def test_stop_displays_current_and_remaining_tasks(self):
        root = self.hidden_root()
        with tempfile.TemporaryDirectory() as folder:
            cfg = default_config()
            cfg["runtime"].update(close_tool_after_run=False, run_dir="logs")
            for i, task in enumerate(cfg["tasks"]):
                task.update(enabled=i < 2, steps=[{"type": "sleep", "seconds": 1}])
            save_config(Path(folder) / "config.json", cfg)
            app = TiaraGui(root, cfg, folder)
            app._set_busy(True)
            with patch("tiara.execution.runner.AdbDevice") as device:
                device.return_value.size.return_value = (1600, 900)
                device.return_value.serial = device.return_value.package = "offline"
                device.return_value.owns_live_emulator.return_value = False
                app.session = runner = ExecutionRunner(cfg, folder, cancel=app.cancel, log=lambda _: None,
                    sleep=lambda _: app.stop(), on_event=lambda event: app.events.put(("event", event)))
                result = runner.run()
                app.events.put(("done", (app.finished, result)))
                app._poll_events()
            self.assertEqual(app.status.get(), "已取消")
            self.assertEqual(app.task_tree.set("launch", "state"), "已取消")
            self.assertEqual(app.task_tree.set("signin", "state"), "未开始")
            self.assertEqual(app.today_tasks["launch"].status, "cancelled")
            self.assertEqual(app.today_tasks["signin"].status, "not_run")
            self.assertIn("尚未开始", app.today_tasks["signin"].message)
            self.assertEqual(result["tasks"][0]["last_step"]["step_index"], 0)
            self.assertFalse(app.busy)

    def test_import_and_parser_do_not_start_gui(self):
        self.assertEqual(application_root(), Path(tiara.__file__).resolve().parents[1])
        self.assertTrue(build_parser().parse_args(["-o"]).unattended)
        self.assertFalse(build_parser().parse_args([]).unattended)

    def test_editor_round_trip_and_no_implicit_limit(self):
        cfg = default_config()
        values = {"wait_image": "login.png", "tap_image": "mail.png", "tap": "0.2,0.5",
                  "swipe": "0.1,0.2,0.8,0.9", "sleep": "1", "repeat": "claim.png",
                  "if_image": "home.png", "game_flow": "quick_battle:虚轴之庭"}
        steps = [new_step(kind, values.get(kind, "")) for kind in STEP_TYPES]
        updated = edit_task(cfg, 1, {"name": "编辑测试"}, json.dumps(steps), '{"type":"daily"}')
        self.assertNotEqual(updated["tasks"][1]["name"], cfg["tasks"][1]["name"])
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            save_config(path, updated)
            loaded = load_config(path)
        self.assertEqual(loaded["tasks"][1]["steps"], steps)
        self.assertEqual(loaded["tasks"][14]["steps"][0]["options"]["max_runs"], 0)

    def test_event_display_ignores_log_phrases(self):
        self.assertIsNone(task_event({"event": "log", "message": "开始: 任务"}))
        self.assertEqual(task_event(dict(event="task_finished", task_id="mail", status="skipped",
                                         message="success")), ("mail", "skipped", "success"))

    def test_farm_forms_keep_distinct_limits_and_slot_defaults(self):
        root = self.hidden_root()
        for task_id, flow, limit, visible in (
            ("stamina_farm", "stamina_farm", 30, True),
            ("bonus_double_stamina", "bonus_double_stamina", 1, False),
            ("stamina_farm_after_presence", "stamina_farm", 0, False),
            ("stamina_farm_after_presence_2", "stamina_farm", 0, True),
        ):
            with self.subTest(task=task_id):
                step = {"type": "game_flow", "flow": flow, "options": {"max_runs": limit}}
                text = tk.Text(root)
                text.insert("1.0", dumps([step]))
                form = ttk.Frame(root)
                apply = combat_fields(form, text, 0, step, task_id)
                self.assertEqual(any("场次上限" in label.cget("text") for label in widgets(form, ttk.Label)), visible)
                modes = list(widgets(form, ttk.Combobox))
                self.assertEqual([m.get() for m in modes[1:]], ["关闭", "关闭", "循环点按"])
                apply()
                self.assertEqual(json.loads(text.get("1.0", "end")), [step])
                modes[1].set("仅进图一次")
                apply()
                options = json.loads(text.get("1.0", "end"))[0]["options"]
                self.assertEqual(options["max_runs"], limit)
                self.assertEqual(options["combat"]["weapons"]["A"]["mode"], "once")
                self.assertEqual(options["combat"]["weapons"]["C"]["mode"], "tap")
                form.destroy()
                text.destroy()

    def test_step_list_reorders_form_and_round_trips_current_json(self):
        root = self.hidden_root()
        errors = []
        root.report_callback_exception = lambda kind, error, trace: errors.append(str(error))
        config = default_config()
        original = config["tasks"][14]["steps"]
        original.insert(0, new_step("sleep", "1"))
        original.append(new_step("swipe", "0.1,0.2,0.3,0.4"))
        with tempfile.TemporaryDirectory() as temp, patch("tiara.ui.editor.messagebox.showerror") as error, \
                patch.object(tk.Toplevel, "deiconify"), patch.object(tk.Toplevel, "grab_set"):
            path = Path(temp) / "config.json"
            task_dialog(root, config, 14, [], lambda cfg, _: save_config(path, cfg))
            root.update()
            tabs = next(widgets(root, ttk.Notebook))
            buttons = {b.cget("text"): b for b in widgets(root, ttk.Button)}
            tabs.select(1)
            root.update()
            buttons["下移"].invoke()
            root.update()
            self.assertEqual(tabs.tab(2, "text"), "战斗参数 1")
            buttons["删除步骤"].invoke()
            root.update()
            self.assertEqual(next(widgets(root, tk.Listbox)).size(), 2)
            tabs.select(2)
            root.update()
            form = tabs.nametowidget(tabs.select())
            slots = next(widgets(form, ttk.LabelFrame))
            next(widgets(slots, ttk.Combobox)).set("循环长按")
            x, = slots.grid_slaves(row=1, column=2)
            self.assertEqual(x.winfo_class(), "TEntry")
            x.delete(0, "end")
            x.insert(0, "1000")
            tabs.select(1)
            root.update()
            text = next(widgets(tabs.nametowidget(tabs.select()), tk.Text))
            draft = json.loads(text.get("1.0", "end"))
            draft[0]["options"]["combat"]["max_cycles"] = 33
            text.delete("1.0", "end")
            text.insert("1.0", dumps(draft))
            root.update()
            tabs.select(2)
            root.update()
            buttons["保存"].invoke()
            error.assert_not_called()
            self.assertFalse(errors)
            steps = load_config(path)["tasks"][14]["steps"]
            self.assertEqual(steps[1], original[2])
            self.assertEqual(steps[0]["options"]["max_runs"], 0)
            combat = steps[0]["options"]["combat"]
            self.assertEqual(combat["weapons"]["A"]["mode"], "hold")
            self.assertEqual(combat["weapons"]["A"]["x"], 1000)
            self.assertEqual(combat["max_cycles"], 33)
            self.assertEqual(original[1]["options"]["combat"]["weapons"]["A"]["mode"], "off")

    def test_unattended_exit_codes_and_lock(self):
        with tempfile.TemporaryDirectory() as tmp, patch("tiara.__main__.application_root", return_value=Path(tmp)), \
                patch("tiara.__main__.say"), patch("tiara.__main__.ExecutionRunner") as runner:
            root = Path(tmp)
            self.assertEqual(main(["-o"]), 1)
            self.assertTrue((root / "config.json").is_file())
            runner.assert_not_called()
            with instance(root, False) as ok:
                self.assertTrue(ok)
                self.assertEqual(main(["-o"]), 1)
            runner.assert_not_called()
            for status in ("success", "nothing_to_do", "failed", "cancelled", "partial"):
                runner.return_value.run.return_value = {"status": status}
                self.assertEqual(main(["-o"]), int(status not in ("success", "nothing_to_do")))
                self.assertEqual(runner.call_args.kwargs["entrypoint"], "-o")

    def test_withdrawn_window_updates_from_actual_events(self):
        root = self.hidden_root()
        with tempfile.TemporaryDirectory() as tmp:
            cfg = default_config()
            for task in cfg["tasks"]:
                task["enabled"] = False
            path = Path(tmp) / "config.json"
            save_config(path, cfg)
            original = path.read_bytes()
            app = TiaraGui(root, cfg, tmp)
            self.assertEqual(len(app.task_tree.get_children()), len(cfg["tasks"]))
            self.assertFalse(root.winfo_ismapped())
            app.events.put(("event", dict(event="task_started", task_id="signin")))
            app._poll_events()
            self.assertEqual(app.task_tree.set("signin", "state"), "执行中")
            self.assertEqual(app.today_tasks["signin"].status, "running")
            app.events.put(("event", dict(event="task_finished", task_id="signin", status="skipped")))
            app._poll_events()
            self.assertEqual(app.task_tree.set("signin", "state"), "跳过")
            self.assertEqual(app.today_tasks["signin"].status, "skipped")
            self.assertEqual(path.read_bytes(), original)

    def test_quick_close_during_model_preload(self):
        script = """
from pathlib import Path
import tkinter as tk
from unittest.mock import patch
from tiara.config import load_config
from tiara.ui.gui import launch
from tiara.__main__ import warm_up
import sys
base = Path(sys.argv[1])
root = tk.Tk()
root.withdraw()
root.after(50, lambda: root.tk.call(root.protocol("WM_DELETE_WINDOW")))
with patch.object(tk, "Tk", return_value=root):
    launch(load_config(base / "config.json"), base, warm_up)
"""
        with tempfile.TemporaryDirectory() as tmp:
            save_config(Path(tmp) / "config.json", default_config())
            result = subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", "-c", script, tmp],
                                    capture_output=True, timeout=45)
            self.assertEqual(result.returncode, 0, result.stderr.decode("utf8", "replace")[:500])
            self.assertNotIn(b"main thread is not in main loop", result.stderr)


if __name__ == "__main__":
    unittest.main()
