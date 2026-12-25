import copy
import io
import queue
import threading
import tkinter as tk
from dataclasses import replace
from pathlib import Path
from tkinter import font, messagebox, simpledialog, ttk
from tkinter.scrolledtext import ScrolledText
from uuid import uuid4

from PIL import Image, ImageTk

from tiara.config import load_config, save_config, task_presets
from tiara.execution.reports import report_day
from tiara.execution.runner import ExecutionRunner
from tiara.recognition.geometry import scale_ratio_point
from tiara.recognition.vision import crop_template, template_path
from tiara.resources import list_templates, missing_templates
from .editor import FREQUENCY_NAMES, STEP_NAMES, dumps, settings_dialog, task_dialog
from .results import ResultTable, recent_reports, report_title, report_warning, run_rows, today_rows


LABELS = {
    "pending": "待执行", "completed": "已完成", "attempted": "已尝试未完成", "disabled": "未启用",
    "outside_schedule": "日期未到", "not_selected": "未选择", "stopped_after_error": "前序失败",
    "not_started": "未开始", "cancelled": "已取消", "success": "已完成", "failed": "失败",
    "partial": "部分完成", "nothing_to_do": "无待执行任务", "running": "执行中", "skipped": "跳过",
}


def task_event(event):
    if event["event"] == "task_started":
        return event["task_id"], "running", ""
    if event["event"] == "step_started":
        step = STEP_NAMES.get(event["step_type"], event["step_type"])
        return event["task_id"], "running", f"步骤 {event['step_index'] + 1} · {step}"
    if event["event"] == "task_finished":
        return event["task_id"], event["status"], event.get("message", "")


def write_text(widget, value, append=False):
    widget.configure(state="normal")
    if not append:
        widget.delete("1.0", "end")
    widget.insert("end", value)
    if append:
        count = int(widget.index("end-1c").split(".")[0]) - 1
        if count > 300:
            widget.delete("1.0", f"{count - 299}.0")
    widget.configure(state="disabled")
    if append:
        widget.see("end")


class TiaraGui:
    def __init__(self, root, config, base):
        self.root = root
        self.config = config
        self.base = Path(base)
        self.path = self.base / "config.json"
        self.raw = self.path.read_bytes()
        self.events = queue.Queue()
        self.cancel = threading.Event()
        self.busy = self.closing = False
        self.session = self.deleted = self.frame = self.selection = self.drag = None
        self.recordings = {}
        self.owned = []
        self.buttons = []
        self.status = tk.StringVar(root, value="就绪")
        self.day = tk.StringVar(root)
        self.today_tasks = {}
        self.reports = []
        root.title("蒂亚拉小助手 NEXT")
        icon = Path(__file__).with_name("tiara.ico")
        if icon.is_file():
            with Image.open(icon) as images:
                photos = [ImageTk.PhotoImage(images.ico.getimage(size), master=root)
                          for size in sorted(images.ico.sizes(), reverse=True)]
            root.iconphoto(True, *photos)
            # On Windows the inherited title-bar icon is rescaled from the large icon.
            root.iconphoto(False, *photos)
        scale = root.winfo_fpixels("1i") / 96
        width = min(round(1120 * scale), root.winfo_screenwidth() - 60)
        height = min(round(760 * scale), root.winfo_screenheight() - 110)
        root.geometry(f"{width}x{height}")
        root.minsize(min(width, round(760 * scale)), min(height, round(520 * scale)))
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.report_callback_exception = self.callback_error
        style = ttk.Style(root)
        style.configure("Treeview", rowheight=round(27 * scale))
        style.configure("Main.TNotebook.Tab", padding=(10, 3))
        self.title_font = font.nametofont("TkDefaultFont").copy()
        self.title_font.configure(size=12, weight="bold")
        bar = ttk.Frame(root, padding=(12, 10))
        bar.pack(fill="x")
        self.button(bar, "运行今日任务", self.start_daily)
        self.stop_button = ttk.Button(bar, text="停止", command=self.stop, state="disabled")
        self.stop_button.pack(side="left", padx=4)
        self.button(bar, "设置", lambda: settings_dialog(root, self.config, self.commit))
        self.button(bar, "重新加载", self.reload)
        ttk.Label(bar, textvariable=self.day).pack(side="right")
        ttk.Label(bar, text="任务日  ").pack(side="right")
        ttk.Label(root, textvariable=self.status, padding=(14, 6), anchor="w").pack(side="bottom", fill="x")
        tabs = self.tabs = ttk.Notebook(root, style="Main.TNotebook")
        tabs.pack(expand=True, fill="both", padx=12)
        today = self.home = ttk.Frame(tabs, padding=8)
        plan = ttk.Frame(tabs, padding=8)
        capture = ttk.Frame(tabs, padding=8)
        records = self.records = ttk.Frame(tabs, padding=8)
        tabs.add(today, text="今日任务")
        tabs.add(plan, text="任务管理")
        tabs.add(capture, text="截图与模板")
        tabs.add(records, text="运行记录")
        self._build_today(today)
        self._build_plan(plan)
        self._build_capture(capture)
        self._build_records(records)
        self.refresh()
        root.after(100, self._poll_events)
        root.after(1000, self._refresh_day)

    def callback_error(self, kind, exc, trace):
        import traceback
        try:
            (self.base / "logs").mkdir(exist_ok=True)
            with (self.base / "logs/error.log").open("a", encoding="utf-8") as stream:
                traceback.print_exception(kind, exc, trace, file=stream)
        except OSError:
            pass
        self.status.set(str(exc))

    def button(self, parent, label, command):
        def invoke():
            if not self.busy and not self.closing:
                try:
                    command()
                except (OSError, ValueError, RuntimeError, KeyError) as exc:
                    messagebox.showerror(label, str(exc), parent=self.root)
        button = ttk.Button(parent, text=label, command=invoke)
        button.pack(side="left", padx=(0, 4))
        self.buttons.append(button)
        return button

    def _build_today(self, page):
        header = ttk.Frame(page)
        header.pack(fill="x", pady=(2, 8))
        self.today_title = ttk.Label(header, font=self.title_font, foreground="#193c42")
        self.today_title.pack(side="left", padx=(0, 12))
        self.run_selected_button = self.button(header, "运行选中任务", self._run_selected_today)
        self.today_hint = ttk.Label(header, foreground="#566574")
        self.today_hint.pack(side="left", padx=4)
        self.button(header, "重置今日任务", self.reset).pack_configure(side="right", padx=(6, 0))
        ttk.Button(header, text="查看记录", command=self._open_latest).pack(side="right")
        self.latest = ttk.Label(header, anchor="e", justify="right")
        self.latest.pack(side="right", fill="x", expand=True, padx=(0, 8))
        self.latest.bind("<Configure>", lambda e: self.latest.configure(wraplength=max(100, e.width - 4)))
        self.today_table = ResultTable(page, today=True)
        self.today_table.pack(fill="both", expand=True)
        self.today_table.tree.bind("<<TreeviewSelect>>", self._select_task, add="+")

    def _selected_today_id(self):
        selected = self.today_table.tree.selection()
        if len(selected) == 1:
            # ResultTable keeps the original row index even when filtered.
            return list(self.today_tasks)[int(selected[0])]

    def _select_task(self, event=None):
        key = self._selected_today_id()
        available = key is not None and key not in self.today_protected
        enabled = available and not self.busy and not self.closing
        self.run_selected_button.configure(state="normal" if enabled else "disabled")
        hint = "" if self.busy else "未选任务"
        if key is not None:
            row = self.today_tasks[key]
            hint = f"已选第 {row.number} 项" if available else row.plan
        self.today_hint.configure(text=hint)
        if event is not None and key is not None:
            self.task_tree.selection_set(key)
            self.task_tree.see(key)

    def _run_selected_today(self):
        key = self._selected_today_id()
        if key is not None and key not in self.today_protected:
            self.run([key])

    def _build_records(self, page):
        bar = ttk.Frame(page)
        bar.pack(fill="x", pady=(0, 8))
        ttk.Label(bar, text="运行时间").pack(side="left", padx=(0, 6))
        self.record_picker = ttk.Combobox(bar, state="readonly", width=38)
        self.record_picker.pack(side="left", fill="x", expand=True, padx=(0, 8))
        self.record_picker.bind("<<ComboboxSelected>>", self._show_record)
        self.raw_view = tk.BooleanVar(self.root)
        ttk.Checkbutton(bar, text="原始数据", variable=self.raw_view, command=self._show_record).pack(
            side="left", padx=(0, 12))
        self.button(bar, "刷新", self.history)
        self.button(bar, "重置今日任务", self.reset)
        self.warning = ttk.Label(page, foreground="#aa202c", wraplength=690)
        self.record_table = ResultTable(page)
        self.report = ScrolledText(page, state="disabled", wrap="word")

    def _open_latest(self):
        self.tabs.select(self.records)
        self.raw_view.set(False)
        if self.reports:
            self.record_picker.current(0)
        self._show_record()

    def _show_record(self, event=None):
        index = self.record_picker.current()
        report = self.reports[index] if index >= 0 else None
        self.record_table.pack_forget()
        self.report.pack_forget()
        self.warning.pack_forget()
        if report and (warning := report_warning(report)):
            self.warning.configure(text=warning)
            self.warning.pack(fill="x", pady=(0, 6))
        if self.raw_view.get():
            write_text(self.report, dumps(report) if report else "暂无记录")
            self.report.pack(fill="both", expand=True)
        else:
            self.record_table.filter = "all"
            self.record_table.render(run_rows(report, self.config["tasks"]) if report else [])
            self.record_table.pack(fill="both", expand=True)

    def _build_plan(self, page):
        bar = ttk.Frame(page)
        bar.pack(fill="x", pady=(0, 8))
        self.button(bar, "测试当前任务", lambda: self.run([self.selected()["id"]]))
        self.button(bar, "编辑", self.edit)
        self.button(bar, "添加", self.add)
        self.button(bar, "上移", lambda: self.move(-1))
        self.button(bar, "下移", lambda: self.move(1))
        self.button(bar, "删除", self.remove)
        self.button(bar, "撤销删除", self.undo)
        split = ttk.Panedwindow(page, orient="vertical")
        split.pack(fill="both", expand=True)
        holder = ttk.Frame(split)
        split.add(holder, weight=4)
        columns = [("number", "序号", 48), ("name", "任务", 225), ("freq", "频率", 90),
                   ("state", "状态", 112), ("message", "执行详情", 300)]
        tree = self.task_tree = ttk.Treeview(holder, columns=[k for k, _, _ in columns],
                                            height=16, show="headings", selectmode="browse")
        for key, label, width in columns:
            tree.heading(key, text=label, anchor="w")
            tree.column(key, width=width, minwidth=45, stretch=key in ("name", "message"))
        for status, color in (("success", "#147257"), ("failed", "#b63025"), ("running", "#1660b5"),
                              ("disabled", "#73777b"), ("skipped", "#865315")):
            tree.tag_configure(status, foreground=color)
        scroll = ttk.Scrollbar(holder, command=tree.yview)
        scroll.pack(side="right", fill="y")
        tree.configure(yscrollcommand=scroll.set)
        tree.pack(fill="both", expand=True)
        tree.bind("<Double-1>", lambda e: self.edit() if not self.busy and tree.selection() else None)
        self.log_text = ScrolledText(split, height=7, state="disabled", wrap="word")
        split.add(self.log_text, weight=1)

    def _refresh_day(self):
        if not self.busy and self.day.get() != str(ExecutionRunner(self.config, self.base).today):
            self.refresh()
        self.root.after(1000, self._refresh_day)

    def refresh(self, selected=0, latest=None):
        runner = ExecutionRunner(self.config, self.base)
        self.day.set(str(runner.today))
        self.templates = runner.templates
        self.logs = runner.run_dir
        self.refresh_templates()
        tree = self.task_tree
        tree.delete(*tree.get_children())
        try:
            rows = runner.preview()
            completed = runner.state.load().get(self.day.get(), [])
        except RuntimeError as exc:
            self.status.set(str(exc))
            rows, completed = [], []
        for i, (task, row) in enumerate(zip(self.config["tasks"], rows)):
            tree.insert("", "end", iid=task["id"], values=(i + 1, task["name"], FREQUENCY_NAMES[task["frequency"]],
                        LABELS[row["status"]], row["reason"]), tags=(row["status"],))
        if rows:
            iid = rows[min(selected, len(rows)-1)]["id"]
            tree.selection_set(iid)
            tree.see(iid)
        self.reports = recent_reports(self.logs, self.config["runtime"], self.day.get(), latest)
        self.record_picker.configure(values=[report_title(report) for report in self.reports])
        if self.reports:
            self.record_picker.current(0)
        else:
            self.record_picker.set("")
        if self.reports and report_day(self.reports[0], self.config["runtime"]) == self.day.get():
            self.latest.configure(text="最近一轮   " + report_title(self.reports[0], self.day.get()))
        else:
            self.latest.configure(text="今日暂无运行记录")
        self._show_record()
        self.today_tasks = today_rows(self.config, self.day.get(), rows, completed, self.reports)
        self.today_protected = {row["id"] for row in rows if row["status"] in ("completed", "attempted")}
        self._render_today()

    def _render_today(self, current=None):
        rows = self.today_tasks.values()
        count = sum(row.executed for row in rows)
        self.today_title.configure(text=f"已执行 {count} / {len(rows)} 项")
        self.today_table.render(rows, current)
        self._select_task()

    def selected(self):
        if not self.task_tree.selection():
            raise ValueError("请选择任务")
        return self.config["tasks"][self.index()]

    def index(self):
        return self.task_tree.index(self.task_tree.selection()[0])

    def commit(self, config, index=0):
        if self.path.read_bytes() != self.raw:
            raise RuntimeError("配置已在其他程序中更改，请重新加载后编辑")
        if self.recordings.keys() - {task["id"] for task in config["tasks"]}:
            raise RuntimeError("请先保存或放弃该任务的录制，再删除任务或更改 ID")
        save_config(self.path, config)
        self.reload(index)
        self.status.set("配置已保存")

    def reload(self, index=0):
        self.config = load_config(self.path)
        self.raw = self.path.read_bytes()
        self.frame = None
        self.canvas.delete("all")
        self.refresh(index)

    def edit(self):
        self.selected()
        task_dialog(self.root, self.config, self.index(), list_templates(self.templates), self.commit)

    def move(self, delta):
        self.selected()
        i = self.index()
        cfg = copy.deepcopy(self.config)
        tasks = cfg["tasks"]
        if 0 <= i + delta < len(tasks):
            tasks.insert(i + delta, tasks.pop(i))
            self.commit(cfg, i + delta)

    def add(self):
        cfg = copy.deepcopy(self.config)
        tasks = cfg["tasks"]
        existing = {t["id"] for t in tasks}
        presets = task_presets()
        missing = [p for p in presets if p["id"] not in existing]
        window = tk.Toplevel(self.root)
        window.title("添加任务")
        window.transient(self.root)
        box = ttk.Combobox(window, values=["自定义任务"] + [p["name"] for p in missing], state="readonly", width=38)
        box.current(0)
        box.pack(padx=16, pady=14)
        def choose():
            selected = box.current()
            window.destroy()
            index = len(tasks)
            if selected:
                item = missing[selected-1]
                order = [p["id"] for p in presets]
                index = next((n for n, t in enumerate(tasks) if t["id"] in order and
                              order.index(t["id"]) > order.index(item["id"])), index)
            else:
                item = dict(id="custom_" + uuid4().hex[:10], name="自定义任务", kind="custom", enabled=True,
                            frequency="every_run", schedule={"type": "daily"}, steps=[])
            tasks.insert(index, item)
            task_dialog(self.root, cfg, index, list_templates(self.templates), self.commit)
        ttk.Button(window, text="继续", command=choose).pack(pady=(0, 14))
        window.grab_set()

    def remove(self):
        task = self.selected()
        if messagebox.askyesno("删除任务", f"删除「{task['name']}」？", parent=self.root):
            i = self.index()
            cfg = copy.deepcopy(self.config)
            cfg["tasks"].pop(i)
            self.commit(cfg, i)
            self.deleted = (i, task)

    def undo(self):
        if self.deleted:
            i, task = self.deleted
            cfg = copy.deepcopy(self.config)
            cfg["tasks"].insert(i, task)
            self.commit(cfg, i)
            self.deleted = None

    def _update_row(self, key, status, message):
        if self.task_tree.exists(key):
            self.task_tree.set(key, "state", LABELS.get(status, status))
            self.task_tree.set(key, "message", message)
            self.task_tree.item(key, tags=(status,))
            if status == "running":
                self.task_tree.see(key)

    def history(self):
        self.refresh(self.index() if self.task_tree.selection() else 0)

    def reset(self):
        day = self.day.get()
        if not messagebox.askyesno(
            "重置今日任务", f"清空任务日 {day} 的全部执行记录？\n\n"
            "下次运行将从头执行当日计划，可能再次消耗体力。其他日期的记录和排错日志会保留。",
            parent=self.root, default=messagebox.NO,
        ):
            return
        if self.path.read_bytes() != self.raw:
            raise RuntimeError("配置已在其他程序中更改，请重新加载后再重置")
        ExecutionRunner(self.config, self.base).reset_today(expected_day=day)
        self.today_table.filter = "all"
        write_text(self.log_text, "")
        self.refresh()
        self.status.set("今日任务已重置，可从头运行")

    def _set_busy(self, busy):
        self.busy = busy
        for button in self.buttons:
            button.configure(state="disabled" if busy else "normal")
        self._select_task()
        self.stop_button.configure(state="normal" if busy else "disabled")

    def background(self, action, done):
        if self.busy:
            return
        self.cancel.clear()
        self._set_busy(True)
        def work():
            try:
                result = action()
            except Exception as exc:
                self.events.put(("error", str(exc)))
            else:
                self.events.put(("done", (done, result)))
        threading.Thread(target=work).start()

    def start_daily(self):
        self.run(None)

    def run(self, ids):
        if self.busy:
            return
        self.today_table.filter = "all"
        self.reload(self.index() if self.task_tree.selection() else 0)
        if ids is None:
            self.tabs.select(self.home)
        self.latest.configure(text="正在运行选中任务" if ids else "正在执行今日任务")
        self.status.set("运行中")
        write_text(self.log_text, "")
        self.session = runner = ExecutionRunner(self.config, self.base, cancel=self.cancel,
            log=lambda s: self.events.put(("log", s)), on_event=lambda e: self.events.put(("event", e)))
        self.background(lambda: runner.run(task_ids=ids, force=ids is not None), self.finished)

    def finished(self, result):
        if self.session._device is not None and self.session.device.owns_live_emulator():
            self.owned.append(self.session.device)
        self.session = None
        self.refresh(self.index() if self.task_tree.selection() else 0, latest=result)
        for row in result["tasks"] + result["not_run"]:
            if row["status"] == "not_selected":
                continue
            self._update_row(row["task_id"], row["status"], row.get("message", row.get("reason", "")))
        self.status.set(LABELS[result["status"]])
        if result.get("setup_error"):
            self.status.set(result["setup_error"])
        if result.get("log_errors"):
            self.status.set("日志写入失败，请检查运行记录")
        if not self.closing and result["status"] != "cancelled" and self.config["runtime"]["close_tool_after_run"]:
            self.owned.clear()
            self.close()

    def stop(self):
        if self.busy:
            self.cancel.set()
            self.status.set("停止中")

    def _poll_events(self):
        for _ in range(150):
            try:
                kind, value = self.events.get_nowait()
            except queue.Empty:
                break
            if kind == "event":
                state = task_event(value)
                if state:
                    self._update_row(*state)
                    key, status, message = state
                    if key in self.today_tasks:
                        row = replace(self.today_tasks[key], status=status, message=message,
                                      time=value.get("timestamp", "")[11:19])
                        self.today_tasks[key] = row
                        self._render_today(row)
            elif kind == "log":
                write_text(self.log_text, value + "\n", append=True)
            else:
                self._set_busy(False)
                if kind == "done":
                    callback, result = value
                    try:
                        callback(result)
                    except Exception as exc:
                        self.callback_error(type(exc), exc, exc.__traceback__)
                else:
                    if self.session is not None:
                        self.session = None
                        self.history()
                    self.status.set("操作失败")
                    write_text(self.log_text, value + "\n", append=True)
        if self.closing and not self.busy:
            if self.owned:
                owned, self.owned = self.owned, []
                self.background(lambda: [device.stop_emulator() for device in owned], lambda _: None)
            else:
                self.root.destroy()
                return
        self.root.after(100, self._poll_events)

    def close(self):
        if self.recordings and not messagebox.askyesno("退出", "放弃尚未保存的录制并退出？", parent=self.root):
            return
        self.closing = True
        self.stop()

    def _build_capture(self, page):
        bar = ttk.Frame(page)
        bar.pack(fill="x", pady=(0, 8))
        self.button(bar, "检查连接", lambda: self.capture(True))
        self.button(bar, "获取截图", self.capture)
        self.mode = tk.StringVar(self.root, "crop")
        for kind, label in (("crop", "裁剪"), ("tap", "点击设备")):
            ttk.Radiobutton(bar, text=label, value=kind, variable=self.mode).pack(side="left", padx=6)
        self.record = tk.BooleanVar(self.root)
        ttk.Checkbutton(bar, text="记录点击步骤", variable=self.record).pack(side="left")
        self.button(bar, "保存模板", self.save_template)
        self.button(bar, "刷新", self.refresh_templates)
        self.recording_bar = ttk.Frame(page)
        self.button(self.recording_bar, "保存录制", self.save_recording)
        self.button(self.recording_bar, "放弃录制", self.discard_recording)
        self.recording_info = ttk.Label(self.recording_bar, wraplength=480)
        self.recording_info.pack(side="left", padx=6)
        self.resources = tk.Listbox(page, width=26, exportselection=False)
        self.resources.pack(side="right", fill="y", padx=(8, 0))
        self.canvas = tk.Canvas(page, background="#252729", highlightthickness=0)
        self.canvas.pack(fill="both", expand=True)
        self.canvas.bind("<Configure>", self.render_frame)
        self.canvas.bind("<ButtonPress-1>", self.press)
        self.canvas.bind("<B1-Motion>", self.motion)
        self.canvas.bind("<ButtonRelease-1>", self.release)

    def refresh_templates(self):
        self.resources.delete(0, "end")
        for name in list_templates(self.templates):
            self.resources.insert("end", name)
        for name in missing_templates(self.config, self.base):
            self.resources.insert("end", "缺失 · " + name)
        for name in list_templates(self.base / "assets"):
            self.resources.insert("end", "内置 · " + name)

    def capture(self, doctor=False):
        runner = ExecutionRunner(load_config(self.path), self.base, cancel=self.cancel)
        def work():
            device = runner.device
            device.connect()
            if doctor:
                installed = device.installed()
                return f"{device.serial}  {device.size()}  游戏" + ("已安装" if installed else "未安装")
            return device.screen(), device.serial
        def done(result):
            if doctor:
                self.status.set(result)
            else:
                png, serial = result
                with Image.open(io.BytesIO(png)) as shot:
                    self.frame = png, serial, shot.convert("RGB")
                self.selection = self.drag = None
                self.render_frame()
                self.status.set(serial)
        self.background(work, done)

    def render_frame(self, event=None):
        self.canvas.delete("all")
        if self.frame is None:
            return
        image = self.frame[2].copy()
        image.thumbnail((max(1, self.canvas.winfo_width()), max(1, self.canvas.winfo_height())))
        self.photo = ImageTk.PhotoImage(image, master=self.root)
        self.canvas.create_image(0, 0, anchor="nw", image=self.photo)
        if self.selection:
            self.draw_box()

    def point(self, event):
        return (min(1, max(0, event.x / self.photo.width())), min(1, max(0, event.y / self.photo.height())))

    def press(self, event):
        if self.frame and not self.busy and event.x < self.photo.width() and event.y < self.photo.height():
            self.drag = self.point(event)

    def draw_box(self):
        self.canvas.delete("selection")
        box = [v * size for v, size in zip(self.selection, [self.photo.width(), self.photo.height()] * 2)]
        self.canvas.create_rectangle(*box, tags="selection", outline="#35ebbb", width=2)

    def motion(self, event):
        if self.drag and self.mode.get() == "crop":
            x, y = self.point(event)
            a, b = self.drag
            self.selection = (min(a, x), min(b, y), max(a, x), max(b, y))
            self.draw_box()

    def release(self, event):
        if not self.drag or self.busy or not self.frame:
            return
        self.motion(event)
        start, self.drag = self.drag, None
        x, y = self.point(event)
        if self.mode.get() != "tap" or max(abs(x-start[0]), abs(y-start[1])) >= 0.02:
            return
        target = self.task_tree.selection() if self.record.get() else ()
        _, serial, image = self.frame
        self.frame = None
        self.canvas.delete("all")
        runner = ExecutionRunner(load_config(self.path), self.base, cancel=self.cancel)
        def work():
            with runner.exclusive():
                device = runner.device
                device.connect()
                if device.serial != serial or device.size() != image.size:
                    raise RuntimeError("设备或画面尺寸已变化，请重新获取模拟器截图")
                device.tap(*scale_ratio_point(x, y, *image.size))
        def done(_):
            if target and not self.closing:
                self.recordings.setdefault(target[0], []).append(
                    dict(type="tap", x=round(x, 4), y=round(y, 4), wait=0.5))
                self.recording_info.configure(text="、".join(
                    f"{key} ({len(steps)})" for key, steps in self.recordings.items()))
                self.recording_bar.pack(fill="x", before=self.resources, pady=(0, 8))
            if not self.closing:
                self.root.after(600, lambda: self.capture() if not self.busy and not self.closing else None)
        self.background(work, done)

    def save_recording(self):
        if not self.recordings:
            return
        cfg = copy.deepcopy(self.config)
        for task in cfg["tasks"]:
            task["steps"].extend(self.recordings.get(task["id"], ()))
        self.commit(cfg, self.index() if self.task_tree.selection() else 0)
        self.discard_recording()

    def discard_recording(self):
        self.recordings.clear()
        self.recording_bar.pack_forget()

    def save_template(self):
        if self.frame is None or not self.selection:
            raise ValueError("尚未选取区域")
        name = simpledialog.askstring("保存模板", "模板名", parent=self.root)
        if name:
            path = template_path(self.templates, name if name.lower().endswith(".png") else name + ".png")
            if path.exists() and not messagebox.askyesno("保存模板", f"覆盖 {path.name}？", parent=self.root):
                return
            crop_template(self.frame[0], self.selection, path)
            self.refresh_templates()


def launch(config, base, warm_up=None):
    root = tk.Tk()
    app = TiaraGui(root, config, base)
    preload = threading.Thread(target=warm_up, args=(config,)) if warm_up else None
    if preload:
        preload.start()
    try:
        root.mainloop()
    finally:
        # Keep Tk references on this thread while the model loader may trigger GC.
        if preload:
            preload.join()
        del app
