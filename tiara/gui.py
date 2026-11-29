"""界面：tkinter 原生窗口。

设备操作和任务运行都在后台线程执行，界面线程只负责显示；后台线程通过事件队列把日志和结果交回界面线程。
"""
from __future__ import annotations

import copy
import io
import json
import queue
import threading
from datetime import datetime
from pathlib import Path
from tkinter import BooleanVar, Button, Canvas, StringVar, Text, Tk, Toplevel, messagebox
from tkinter import ttk

from PIL import Image, ImageTk

from . import labels, log_error
from .adb import Device
from .config import ConfigError, execution_day, load_config, save_config, task_presets
from .flows import weapon_plan
from .runner import Runner, load_latest_report
from .vision import VisionError, crop_template, template_path

FONT = "Microsoft YaHei UI"
GREEN, RED, AMBER, BLUE, GRAY, ACCENT = "#215a41", "#a43c37", "#755823", "#31527a", "#53665e", "#17684f"
TONES = {"ok": GREEN, "warn": AMBER, "bad": RED, "run": BLUE, "muted": GRAY}
PLAN_TONES = {"completed": "ok", "attempted": "warn", "disabled": "muted", "outside_schedule": "muted"}
TASK_TONES = {"success": "ok", "skipped": "warn", "failed": "bad", "cancelled": "muted"}
SETTINGS = (  # (配置节, 字段, 界面文字)
    ("emulator", "adb_path", "ADB 程序路径"), ("emulator", "serial", "设备地址 / 序列号"),
    ("emulator", "executable", "模拟器程序路径（可选）"), ("emulator", "package", "游戏包名"),
    ("emulator", "launch_delay", "模拟器启动等待秒数"), ("runtime", "image_timeout", "识图超时（秒）"),
    ("runtime", "daily_reset_at", "任务日刷新时间（HH:MM）"),
)
SETTING_TEXT = {(section, key): text for section, key, text in SETTINGS}
FLAGS = (("runtime", "stop_on_error", "失败后停止"), ("runtime", "close_tool_after_run", "运行结束后关闭工具"),
         ("runtime", "ocr_legacy_upscale", "OCR 兼容模式"),
         ("emulator", "stop_after_run", "运行结束后关闭本工具启动的模拟器"))
NUMBERS = {"launch_delay", "image_timeout"}
LOG_HINT = "本次打开后还没有运行。日志只保留最近一轮运行，关闭工具后清空。"
GRID = {  # “ADB 与模拟器”里各字段的位置：(行, 列)
    ("emulator", "adb_path"): (0, 0), ("emulator", "serial"): (0, 1),
    ("emulator", "executable"): (1, 0), ("emulator", "package"): (1, 1), ("emulator", "launch_delay"): (2, 0),
}
SCROLLERS: list = []
ICON = Path(__file__).with_name("icon.png")
ICON_SIZES = (16, 20, 24, 32, 40, 48, 64, 96, 128, 256)
FACE = (0.21, 0.215, 0.92, 0.933)  # 小尺寸的取景范围（相对画面）：中部偏上的正方形，默认这张图里正好是脸


def icon_frames() -> dict[int, Image.Image]:
    """程序图标各个尺寸的画面。48 像素及以下取脸部特写——整张图缩到这么小就看不清了；以上取整张图。"""
    with Image.open(ICON) as image:
        image = image.convert("RGBA")
    left, top, right, bottom = FACE
    face = image.crop((round(left * image.width), round(top * image.height),
                       round(right * image.width), round(bottom * image.height)))
    frames = {}
    for size in ICON_SIZES:
        part = face if size <= 48 else image
        side = max(part.size)
        square = Image.new("RGBA", (side, side), (0, 0, 0, 0))
        square.paste(part, ((side - part.width) // 2, (side - part.height) // 2))
        frames[size] = square.resize((size, size), Image.Resampling.LANCZOS)
    return frames


def clear(widget) -> None:
    for child in widget.winfo_children():
        child.destroy()


def descendants(widget):
    for child in widget.winfo_children():
        yield child
        yield from descendants(child)


def wheel(event) -> None:
    """滚轮滚动指针所在的滚动容器；文本框自己还能滚动时先滚它自己。"""
    widget = event.widget
    kind = widget.winfo_class()
    if kind in ("Text", "Treeview", "Listbox") and (kind != "Text" or widget.yview() != (0.0, 1.0)):
        return
    while widget is not None:
        for scroller in SCROLLERS:
            if widget is scroller.body or widget is scroller.canvas:
                scroller.canvas.yview_scroll(int(-event.delta / 120), "units")
                return
        widget = getattr(widget, "master", None)


class ScrollFrame(ttk.Frame):
    """竖向可滚动的容器，内容放在 body 里。"""

    def __init__(self, master):
        super().__init__(master)
        self.canvas = Canvas(self, highlightthickness=0, borderwidth=0)
        bar = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=bar.set)
        bar.pack(side="right", fill="y")
        self.canvas.pack(side="left", fill="both", expand=True)
        self.body = ttk.Frame(self.canvas)
        self._window = self.canvas.create_window((0, 0), window=self.body, anchor="nw")
        self.body.bind("<Configure>", lambda event: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        self.canvas.bind("<Configure>", lambda event: self.canvas.itemconfigure(self._window, width=event.width))
        SCROLLERS.append(self)


def labeled(parent, text: str) -> ttk.Frame:
    """上面一行小字说明、下面放控件的格子；由调用者决定放在哪。"""
    holder = ttk.Frame(parent)
    ttk.Label(holder, text=text, style="Hint.TLabel").pack(anchor="w")
    return holder


def entry(parent, variable, width=None) -> ttk.Entry:
    widget = ttk.Entry(parent, textvariable=variable, width=width)
    widget.pack(fill="x")
    return widget


def choice(parent, variable, values, width=None) -> ttk.Combobox:
    widget = ttk.Combobox(parent, textvariable=variable, values=values, state="readonly", width=width)
    widget.pack(fill="x")
    return widget


def hint(app, parent, text: str) -> ttk.Label:
    """灰色小字说明；换行宽度跟随所在容器的宽度。"""
    label = ttk.Label(parent, text=text, style="Hint.TLabel", justify="left", wraplength=app.px(560))
    label.pack(anchor="w", padx=4, pady=(2, 0))
    parent.bind("<Configure>", lambda event: label.configure(wraplength=max(app.px(200), event.width - app.px(28))), add="+")
    return label


def group(parent, text: str, **pack) -> ttk.LabelFrame:
    frame = ttk.LabelFrame(parent, text=text, padding=(10, 6))
    if pack:
        frame.pack(**pack)
    return frame


def table(parent, columns, headings, widths, height, px=lambda value: value) -> tuple[ttk.Frame, ttk.Treeview]:
    """带滚动条的列表。返回 (外框, 列表控件)。"""
    frame = ttk.Frame(parent)
    tree = ttk.Treeview(frame, columns=columns, show="headings", height=height, selectmode="none")
    for column, text, width in zip(columns, headings, widths):
        tree.heading(column, text=text)
        centered = column in ("order", "status", "state")
        tree.column(column, width=px(width), minwidth=px(width) if centered else px(60), stretch=not centered,
                    anchor="center" if centered else "w")
    bar = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
    tree.configure(yscrollcommand=bar.set)
    tree.pack(side="left", fill="both", expand=True)
    bar.pack(side="right", fill="y")
    for tone, color in TONES.items():
        tree.tag_configure(tone, foreground=color)
    return frame, tree


def watch(widget, callback, *events) -> None:
    """控件上的输入事件触发 callback；控件已销毁时不再触发。"""
    for event in events or ("<KeyRelease>",):
        widget.bind(event, lambda _event: callback() if widget.winfo_exists() else None)


class App:
    def __init__(self, root: Tk, base: Path):
        self.root = root
        self.base = Path(base)
        self.config_path = self.base / "config.json"
        self.events = queue.Queue()
        self.closing_event = threading.Event()
        self.auto_closing = False
        self.cancel: threading.Event | None = None
        self.running = False
        self.busy = 0
        self.config: dict | None = None
        self.saved_raw = None
        self.dirty = False
        self.filling = False       # 程序自己往控件里填内容时不算修改
        self.removed: list[tuple[int, dict]] = []
        self.selected = 0
        self.plan: list[dict] = []
        self.plan_date = ""
        self.stamp = None
        self.overlay: dict[str, tuple[str, str, str]] = {}
        self.run_order: list[str] = []
        self.run_device: Device | None = None
        self.run_close_after = False
        self.result: dict | None = None
        self.last_result: dict | None = None
        self.owned: list[Device] = []
        self.logs: list[str] = []
        self.frame = None       # (PNG, (宽, 高), 设备地址)
        self.frame_tappable = False   # 运行中截的图只能看：等运行结束，画面早就变了
        self.shown = None       # 截图在画布上的位置：(显示宽, 显示高, 左, 上)
        self.selection = None
        self.drag = None
        self.templates_dir = self.base / "templates"
        self.settings_vars: dict[tuple[str, str], object] = {}
        self.combat_vars: dict[int, dict] = {}
        self.json_shown = False
        self.now = datetime.now  # 任务日按这个时钟计算；测试里换成固定时间
        # 版面按 96 DPI 设计，再按屏幕缩放倍数放大；字体本身按点数计算，会自动缩放。
        self.scale = float(root.tk.call("tk", "scaling")) / 1.3325
        root.title(labels.TITLE)
        self.icons = [ImageTk.PhotoImage(frame) for frame in icon_frames().values()]  # 得一直拿着，否则图标会被回收
        root.iconphoto(True, *self.icons)  # 之后新建的对话框也用这组图标
        root.geometry(f"{self.px(1100)}x{self.px(780)}")
        root.minsize(self.px(900), self.px(640))
        self._style()
        self.tabs = ttk.Notebook(root)
        self.tabs.pack(fill="both", expand=True)
        self.tabs.bind("<<NotebookTabChanged>>", lambda event: self.refresh_plan())
        self._build_home()
        self._build_manage()
        self._build_settings()
        self._build_capture()
        self._build_records()
        self._build_status_bar()
        root.protocol("WM_DELETE_WINDOW", self.begin_close)
        root.bind_all("<MouseWheel>", wheel)
        root.report_callback_exception = self._callback_error
        root.after(100, self.poll)
        root.after(1000, self.tick)

    def px(self, value: float) -> int:
        return round(value * self.scale)

    def _style(self):
        for name in ("TkDefaultFont", "TkTextFont", "TkHeadingFont", "TkCaptionFont", "TkSmallCaptionFont", "TkTooltipFont"):
            self.root.tk.call("font", "configure", name, "-family", FONT)
        style = ttk.Style(self.root)
        style.configure("TButton", padding=(8, 3))
        style.configure("Compact.TButton", width=0, padding=(6, 2))  # 原生主题给按钮的最小宽度约 11 个字符
        style.configure("Treeview", rowheight=self.px(24), background="white")
        style.configure("Muted.TLabel", foreground=GRAY)
        style.configure("Hint.TLabel", foreground=GRAY, font=(FONT, 9))
        style.configure("Title.TLabel", font=(FONT, 14, "bold"))
        style.configure("Heading.TLabel", font=(FONT, 11, "bold"))
        style.configure("State.TLabel", font=(FONT, 12, "bold"))
        style.configure("Last.TLabel", font=(FONT, 11, "bold"))
        style.configure("Primary.TButton", font=(FONT, 10, "bold"))
        style.configure("Tiny.TButton", padding=(2, 0))
        style.configure("Accent.TFrame", background="#eef4f0")
        style.configure("Current.TFrame", background="#e4efe7")

    def page(self, attribute: str, text: str, scrollable=False) -> ttk.Frame:
        page = ttk.Frame(self.tabs, padding=12)
        self.tabs.add(page, text=text)
        setattr(self, attribute, page)
        if scrollable:
            body = ScrollFrame(page)
            body.pack(fill="both", expand=True)
            return body.body
        return page

    # ---- 载入与保存 ----

    def load(self) -> bool:
        try:
            self.reload()
        except (ConfigError, OSError) as exc:
            messagebox.showerror("无法读取配置", f"{exc}\n\n请修正 {self.config_path} 后重新打开助手。", parent=self.root)
            return False
        try:
            self.last_result = load_latest_report(self.base / self.config["runtime"].get("run_dir", "logs"))
        except (OSError, TypeError, ValueError) as exc:
            self.flash(f"无法载入上次运行记录：{exc}", error=True)
        self.render_result()
        self.render_home()
        return True

    def saved_config(self) -> dict:
        return load_config(self.config_path)

    def reload(self) -> None:
        self.config = self.saved_config()
        self.saved_raw = self.config_path.read_bytes()
        self.dirty = False
        self.removed = []
        self.templates_dir = (self.base / self.config["runtime"].get("template_dir", "templates")).resolve()
        self.selected = min(self.selected, max(0, len(self.config["tasks"]) - 1))
        self.show_settings()
        self.render_tasks()
        self.render_templates()
        self.refresh_plan()

    def save(self) -> None:
        self.apply_editor()
        self.collect_settings()
        if self.config_path.read_bytes() != self.saved_raw:
            raise ConfigError("配置文件已被其他程序修改，请重新打开助手后再保存，避免覆盖外部修改")
        save_config(self.config_path, self.config)
        self.reload()
        self.flash("配置已保存")

    def save_clicked(self) -> None:
        try:
            self.save()
        except (ConfigError, OSError, ValueError) as exc:
            self.failure(exc)

    def mark_dirty(self) -> None:
        if not self.filling:
            self.dirty = True
            self.update_controls()

    # ---- 线程与提示 ----

    def background(self, action, done) -> None:
        """在后台线程执行 action()，结束后在界面线程调用 done(结果或异常)。"""
        def worker():
            try:
                outcome = action()
            except Exception as exc:  # 交给界面线程显示
                outcome = exc
            self.events.put((done, outcome))

        threading.Thread(target=worker, daemon=True).start()

    def alive(self) -> bool:
        try:
            return bool(self.root.winfo_exists())
        except Exception:
            return False

    def poll(self):
        try:
            # 处理事件的过程中窗口可能被关掉（例如运行结束后自动关闭），之后不能再碰控件。
            while self.alive():
                try:
                    done, outcome = self.events.get_nowait()
                except queue.Empty:
                    return
                done(outcome)
        finally:
            if self.alive():
                self.root.after(100, self.poll)

    def flash(self, message: str, error: bool = False) -> None:
        """在底栏短暂显示一条提示。"""
        self.message_label.configure(text=message, foreground=RED if error else GREEN)
        self.root.after(4500, lambda: self.message_label.configure(text="")
                        if self.message_label.cget("text") == message else None)

    def failure(self, exc: Exception) -> None:
        self.flash(str(exc) or exc.__class__.__name__, error=True)

    def _callback_error(self, kind, value, _traceback):
        log_error("界面回调")
        if self.alive():
            self.flash(f"界面出错：{value}", error=True)

    def log(self, line: str) -> None:
        """后台线程用：把一行日志交给界面线程。"""
        self.events.put((self._append_log, line))

    @property
    def free(self) -> bool:
        return self.config is not None and not self.running and not self.busy and not self.closing_event.is_set()

    @property
    def stopping(self) -> bool:
        return self.cancel is not None and self.cancel.is_set()

    # ---- 首页 ----

    def _build_home(self):
        home = self.page("home", "首页")
        heading = ttk.Frame(home)
        heading.pack(fill="x")
        ttk.Label(heading, text="今日任务", style="Title.TLabel").pack(side="left")
        self.date_label = ttk.Label(heading, style="Muted.TLabel")
        self.date_label.pack(side="left", padx=(12, 0))
        status = ttk.Frame(home, style="Accent.TFrame", padding=(14, 8))
        status.pack(fill="x", pady=(8, 0))
        self.state_label = ttk.Label(status, text="● 空闲", style="State.TLabel", foreground=GREEN)
        self.state_label.pack(side="left")
        self.activity_label = ttk.Label(status, style="Muted.TLabel")
        self.activity_label.pack(side="left", padx=(14, 0))
        self.attention_label = ttk.Label(status, foreground=RED)
        self.attention_label.pack(side="left", padx=(14, 0))
        actions = ttk.Frame(home, padding=(0, 10))
        actions.pack(fill="x")
        self.run_button = self._flat_button(actions, "运行今日任务", self.run_today, ACCENT, "white", "#12583f", "#a9b6af")
        self.run_button.pack(side="left")
        self.stop_button = self._flat_button(actions, "停止运行", self.stop, "#ffffff", RED, "#f6e9e6", "#b9c2bd")
        self.stop_button.pack(side="left", padx=(10, 0))
        plan_table, self.plan_tree = table(home, ("order", "name", "state", "note"), ("序号", "任务", "状态", "说明"),
                                           (48, 330, 140, 300), 9, self.px)
        plan_table.pack(fill="both", expand=True)
        self.plan_tree.tag_configure("run", font=(FONT, 9, "bold"))
        last = ttk.Frame(home, padding=(0, 8, 0, 0))
        last.pack(fill="x")
        self.last_label = ttk.Label(last, text="上次运行", style="Last.TLabel")
        self.last_label.pack(side="left")
        self.last_summary = ttk.Label(last, style="Muted.TLabel")
        self.last_summary.pack(side="left", padx=(12, 0))
        ttk.Button(last, text="查看记录", command=lambda: self.tabs.select(self.records)).pack(side="right")

    def _flat_button(self, master, text, command, background, foreground, active, disabled) -> Button:
        return Button(master, text=text, command=command, bg=background, fg=foreground, activebackground=active,
                      activeforeground=foreground, disabledforeground=disabled, relief="flat", borderwidth=0,
                      highlightthickness=0, padx=24, pady=8, cursor="hand2", font=(FONT, 12, "bold"), takefocus=True)

    def run_today(self):
        if self.dirty:
            try:
                self.save()
            except (ConfigError, OSError, ValueError) as exc:
                self.failure(exc)
                return
        self.start_run()

    def stop(self):
        if self.running and not self.stopping:
            self.cancel.set()
            self._append_log("收到停止请求，正在中断当前任务")  # 直接在界面线程里记下，立刻显示“正在停止”

    def start_run(self, task_ids=None):
        if not self.free:
            return
        try:
            config = self.saved_config()
            if self.config_path.read_bytes() != self.saved_raw:
                # 磁盘上的配置被外部改过：界面按新内容重画，免得编辑区里的旧内容之后被写回去。
                self.reload()
            else:
                self.config, self.saved_raw = config, self.config_path.read_bytes()
            config = self.config
            selected = None
            if task_ids is not None:
                selected = list(task_ids)
                unknown = set(selected) - {task["id"] for task in config["tasks"]}
                if not selected or unknown:
                    raise ValueError("、".join(sorted(unknown)) if unknown else "未选择任何任务")
            self.run_order = [item["id"] for item in Runner(config, self.base, log=lambda *_: None, now=self.now).preview(
                task_ids=selected, force=selected is not None) if item["status"] == "pending"]
            self.run_close_after = bool(config["runtime"].get("close_tool_after_run"))
            self.dirty = False
        except (ConfigError, OSError, RuntimeError, ValueError) as exc:
            self.failure(exc)
            return
        self.overlay = {task_id: ("待执行", "", "") for task_id in self.run_order}
        self.logs, self.result = [], None
        self.frame, self.selection = None, None  # 与原程序一致：运行一开始就作废上一次截图
        self.show_frame()
        self.cancel = threading.Event()
        self.running = True
        device = self.run_device = Device(config["emulator"])
        device.cancel = self.cancel
        runner = Runner(config, self.base, device=device, log=self.log, cancel=self.cancel, now=self.now)
        self.render_logs()
        self.background(lambda: runner.run(task_ids=selected, force=selected is not None), self.run_finished)
        self.render_home()

    def run_finished(self, outcome):
        self.running = False
        self.frame, self.selection = None, None  # 运行前截的图已经过时，不能再照着它点击
        self.show_frame()
        if isinstance(outcome, Exception):
            now = datetime.now().isoformat(timespec="seconds")
            outcome = {"status": "failed", "setup_error": str(outcome), "tasks": [], "not_run": [],
                       "started_at": now, "finished_at": now}
            self._append_log(f"运行失败: {outcome['setup_error']}")
        self.result = outcome
        self.owned = [owned for owned in self.owned if owned.owns_live_emulator()]
        if not self.stopping and self.run_device.owns_live_emulator():
            self.owned.append(self.run_device)
        self.overlay = {}
        for row in outcome.get("tasks", []):
            self.overlay[row["id"]] = (labels.TASK_LABELS.get(row["status"], row["status"]), row.get("message", ""),
                                       TASK_TONES.get(row["status"], "muted"))
        for row in outcome.get("not_run", []):
            if row.get("status") in ("stopped_after_error", "not_started"):
                self.overlay[row["id"]] = (labels.PLAN_LABELS[row["status"]], row.get("reason", ""), "warn")
        if outcome["status"] != "nothing_to_do":
            self.last_result = outcome
        self.render_result()
        self.refresh_plan()
        if outcome["status"] != "cancelled" and not self.stopping and self.run_close_after:
            self.log(f"运行结束后关闭工具：{outcome['status']} {outcome.get('setup_error', '')}")
            self.begin_close(auto=True)

    def _append_log(self, line: str):
        if not self.alive():
            return
        self.logs.append(line)
        del self.logs[:-300]
        self.render_logs()
        # 运行中也能删除任务、改任务 ID；已经不在配置里的任务不再跟踪状态，免得后面的日志对不上号。
        known = {task["id"] for task in self.config["tasks"]}
        for task_id in [task_id for task_id in self.overlay if task_id not in known]:
            del self.overlay[task_id]
        if line.startswith("开始: "):
            for task_id in self.run_order:
                if task_id in self.overlay and self.overlay[task_id][0] == "待执行":
                    if self._name(task_id) == line[4:]:
                        self.overlay[task_id] = ("运行中", "", "run")
                    break
        else:
            for task_id, (text, _, _) in self.overlay.items():
                if text == "运行中" and line.startswith(f"{self._name(task_id)}: "):
                    status, _, message = line[len(self._name(task_id)) + 2:].partition(" ")
                    if status in labels.TASK_LABELS:
                        self.overlay[task_id] = (labels.TASK_LABELS[status], message, TASK_TONES[status])
                    break
        self.render_home()

    def _name(self, task_id: str) -> str:
        return next(task["name"] for task in self.config["tasks"] if task["id"] == task_id)

    def render_logs(self):
        # 日志只保留本次打开期间最近一轮运行；刚打开时写一行说明，免得像一个出错的空框。
        self.log_box.configure(state="normal")
        self.log_box.delete("1.0", "end")
        if self.logs:
            self.log_box.insert("end", "\n".join(self.logs))
        else:
            self.log_box.insert("end", LOG_HINT, "hint")
        self.log_box.configure(state="disabled")
        self.log_box.see("end")

    def refresh_plan(self):
        """重新读取已保存配置的今日计划。"""
        if self.config is None or not self.alive():
            return
        try:
            runner = Runner(self.saved_config(), self.base, log=lambda *_: None, now=self.now)
            self.plan, self.plan_date = runner.preview(), runner.today.isoformat()
        except (ConfigError, OSError, RuntimeError) as exc:
            self.plan, self.plan_date = [], ""
            self.flash(f"计划载入失败：{exc}", error=True)
        self.stamp = self._stamp()
        enabled = sum(task["enabled"] for task in self.config["tasks"])
        pending = sum(item["status"] == "pending" for item in self.plan)
        self.plan_summary.configure(
            text=f"{self.plan_date} · 已启用 {enabled} / {len(self.config['tasks'])} 项 · 已保存计划待执行 {pending} 项")
        self.render_home()

    def _stamp(self):
        """配置、执行记录、当日尝试记录和任务日的最后修改情况，用来判断计划是否需要刷新。"""
        day = execution_day(self.config["runtime"], self.now()).isoformat()
        stamp = []
        for path in (self.config_path, self.base / "state.json", self.base / ".daily-attempts" / day):
            try:
                stamp.append(path.stat().st_mtime_ns if path.exists() else None)
            except OSError:
                stamp.append(None)
        return (day, *stamp)

    def tick(self):
        if self.config is not None and self.alive():
            try:
                if self._stamp() != self.stamp:
                    self.refresh_plan()
            except (OSError, RuntimeError):
                pass
            self.root.after(1000, self.tick)

    def render_home(self):
        if self.closing_event.is_set():
            state, color = "● 正在停止任务并保存结果…", AMBER
        elif self.running:
            state, color = ("● 正在停止…" if self.stopping else "● 任务运行中"), AMBER if self.stopping else BLUE
        else:
            state, color = "● 空闲", GREEN
        self.state_label.configure(text=state, foreground=color)
        self.activity_label.configure(text=(self.logs[-1] if self.running and self.logs else "")[:60])
        self.attention_label.configure(text="" if self.running else labels.attention_text(self.result or self.last_result))
        self.date_label.configure(text="任务日 " + (self.plan_date or "—") + (" · 当前显示已保存计划" if self.dirty else ""))
        self.plan_tree.delete(*self.plan_tree.get_children())
        plan = {item["id"]: item for item in self.plan}
        for index, task in enumerate(self.config["tasks"] if self.config else []):
            overlay = self.overlay.get(task["id"])
            if overlay:
                text, note, tone = overlay
            else:
                item = plan.get(task["id"])
                text = labels.PLAN_LABELS.get(item["status"], "") if item else ""
                note = item["reason"] if item and item["status"] == "attempted" else ""
                tone = PLAN_TONES.get(item["status"], "") if item else ""
            self.plan_tree.insert("", "end", values=(index + 1, task["name"], text, note), tags=(tone,) if tone else ())
        result = self.result or self.last_result
        failed = bool(result and result.get("status") == "failed")
        self.last_label.configure(text="上次运行：" + labels.result_outcome(result), foreground=RED if failed else GRAY)
        self.last_summary.configure(text=labels.result_summary(result))
        self.update_controls()

    # ---- 任务管理 ----

    def _build_manage(self):
        manage = self.page("manage", "任务管理")
        heading = ttk.Frame(manage)
        heading.pack(fill="x", pady=(0, 8))
        self.plan_summary = ttk.Label(heading, style="Muted.TLabel")
        self.plan_summary.pack(side="left")
        ttk.Button(heading, text="添加任务", style="Primary.TButton", command=lambda: self.guard(self.add_task_dialog)
                   ).pack(side="right")
        self.undo_button = ttk.Button(heading, text="撤销删除", style="Compact.TButton", command=lambda: self.guard(self.undo_delete))
        body = ttk.PanedWindow(manage, orient="horizontal")
        body.pack(fill="both", expand=True)
        left, right = ScrollFrame(body), ScrollFrame(body)
        left.canvas.configure(width=self.px(470))
        body.add(left, weight=0)
        body.add(right, weight=1)
        self.task_list = ttk.Frame(left.body)
        self.task_list.pack(fill="x")
        self.editor = ttk.Frame(right.body, padding=(10, 0, 10, 20))
        self.editor.pack(fill="both", expand=True)

    def current(self) -> dict | None:
        if self.config and 0 <= self.selected < len(self.config["tasks"]):
            return self.config["tasks"][self.selected]
        return None

    def guard(self, action, *args) -> None:
        """先保证编辑区的内容有效，再执行操作；内容无效时提示并中止。"""
        try:
            self.apply_editor()
            action(*args)
        except (ConfigError, ValueError) as exc:
            self.failure(exc)

    def editor_alive(self) -> bool:
        return hasattr(self, "steps_text") and self.steps_text.winfo_exists()

    def apply_editor(self):
        """把编辑区里的内容写回当前任务；内容无效时抛出 ConfigError。"""
        task = self.current()
        if task is None or not self.editor_alive():
            return
        try:
            schedule = json.loads(self.schedule_text.get("1.0", "end-1c"))
            steps = self.read_steps()
        except json.JSONDecodeError as exc:
            raise ConfigError(f"任务 JSON 格式错误: {exc}") from None
        except ValueError as exc:
            raise ConfigError(str(exc)) from None
        if not isinstance(schedule, dict):
            raise ConfigError("执行日期规则必须是 JSON 对象")
        self._pull_combat_forms(steps)
        task.update(id=self.v_id.get().strip(), name=self.v_name.get().strip(),
                    kind=labels.key_of(labels.KIND_LABELS, self.v_kind.get(), task["kind"]),
                    schedule=schedule, steps=steps)

    def render_tasks(self):
        clear(self.task_list)
        if self.config is None:
            return
        reasons = {item["id"]: item["reason"] for item in self.plan}
        for index, task in enumerate(self.config["tasks"]):
            # 四列固定：勾选、名称、频率、删除。名称再长也不会把后面的按钮挤出去。
            row = ttk.Frame(self.task_list, padding=(6, 4), style="Current.TFrame" if index == self.selected else "TFrame")
            row.pack(fill="x")
            row.columnconfigure(1, weight=1)
            enabled = BooleanVar(value=task["enabled"])

            def toggle(enabled=enabled, index=index):
                self.config["tasks"][index]["enabled"] = enabled.get()
                self.mark_dirty()

            ttk.Checkbutton(row, variable=enabled, command=toggle).grid(row=0, column=0, sticky="nw", pady=2)
            name = ttk.Frame(row)
            name.grid(row=0, column=1, sticky="nsew", padx=4)
            title = ttk.Label(name, text=f"{index + 1}. {task['name']}", wraplength=self.px(230), cursor="hand2")
            title.pack(anchor="w")
            title.bind("<Button-1>", lambda event, index=index: self.guard(self.select, index))
            if task["id"] in reasons:
                ttk.Label(name, text=reasons[task["id"]], style="Hint.TLabel", wraplength=self.px(230)).pack(anchor="w")
            frequency = StringVar(value=labels.FREQUENCY_LABELS.get(task["frequency"], "每天只执行一次"))

            def change(event=None, frequency=frequency, index=index):
                self.config["tasks"][index]["frequency"] = labels.key_of(labels.FREQUENCY_LABELS, frequency.get(), "once_per_day")
                self.mark_dirty()

            # 13 个字符宽才放得下“每次运行都执行”这类 7 个汉字的选项和右边的下拉箭头。
            box = ttk.Combobox(row, textvariable=frequency, values=list(labels.FREQUENCY_LABELS.values()),
                               state="readonly", width=13)
            box.grid(row=0, column=2, padx=2, sticky="w")
            box.bind("<<ComboboxSelected>>", change)
            ttk.Button(row, text="删除", style="Compact.TButton",
                       command=lambda index=index: self.remove_task(index)).grid(row=0, column=3, padx=2, sticky="e")
        if not self.config["tasks"]:
            ttk.Label(self.task_list, text="暂无任务，点击「添加任务」开始。", style="Muted.TLabel", padding=8).pack()
        if self.removed:
            self.undo_button.pack(side="left", padx=(10, 0))
        else:
            self.undo_button.pack_forget()
        self.render_editor()

    def select(self, index: int):
        self.selected = index
        self.render_tasks()

    def move(self, delta: int):
        target = self.selected + delta
        if 0 <= target < len(self.config["tasks"]):
            tasks = self.config["tasks"]
            tasks[self.selected], tasks[target] = tasks[target], tasks[self.selected]
            self.selected = target
            self.mark_dirty()
            self.render_tasks()

    def insert_task(self, task: dict, index: int):
        self.config["tasks"].insert(index, task)
        self.selected = index
        self.mark_dirty()
        self.render_tasks()

    def add_task_dialog(self):
        presets = task_presets()
        order = [preset["id"] for preset in presets]
        dialog = Toplevel(self.root)
        dialog.title("添加任务")
        dialog.transient(self.root)
        dialog.resizable(False, False)
        body = ttk.Frame(dialog, padding=14)
        body.pack(fill="both", expand=True)
        ttk.Label(body, text="内置任务", style="Heading.TLabel").pack(anchor="w")
        grid = ttk.Frame(body)
        grid.pack(fill="x", pady=4)
        for column in range(3):
            grid.columnconfigure(column, weight=1, uniform="presets")
        for index, preset in enumerate(presets):
            added = any(task["id"] == preset["id"] for task in self.config["tasks"])
            suffix = " · 已添加" if added else " · 待配置" if preset["id"] == "festival_event" else ""
            ttk.Button(grid, text=preset["name"] + suffix, style="Compact.TButton", state="disabled" if added else "normal",
                       command=lambda preset=preset: self.add_preset(preset, order, dialog)
                       ).grid(row=index // 3, column=index % 3, sticky="ew", padx=3, pady=3)
        ttk.Label(body, text="自定义任务", style="Heading.TLabel").pack(anchor="w", pady=(10, 0))
        row = ttk.Frame(body)
        row.pack(fill="x", pady=4)
        name = StringVar()
        box = ttk.Entry(row, textvariable=name)
        box.pack(side="left", fill="x", expand=True, padx=(0, 6))
        ttk.Button(row, text="创建", style="Compact.TButton",
                   command=lambda: self.add_custom(name.get(), dialog, box)).pack(side="left")
        box.bind("<Return>", lambda event: self.add_custom(name.get(), dialog, box))
        box.focus_set()
        dialog.grab_set()

    def add_preset(self, preset: dict, order: list[str], dialog: Toplevel):
        task = copy.deepcopy(preset)
        task["enabled"] = preset["id"] != "festival_event"
        self.insert_task(task, labels.preset_insert_index(self.config["tasks"], task["id"], order))
        dialog.destroy()
        self.flash(f"已添加「{task['name']}」，保存后生效")

    def add_custom(self, name: str, dialog: Toplevel, box) -> None:
        name = name.strip()
        if not name:
            box.focus_set()
            return
        tasks = self.config["tasks"]
        self.insert_task({"id": labels.custom_task_id(tasks), "name": name, "kind": "custom", "enabled": True,
                          "frequency": "once_per_day", "schedule": {"type": "daily"}, "steps": []}, len(tasks))
        dialog.destroy()
        self.flash(f"已添加「{name}」，保存后生效")

    def remove_task(self, index: int):
        task, current = self.config["tasks"][index], self.current()
        if not messagebox.askyesno("删除任务", f"删除「{task['name']}」？保存后生效。", parent=self.root):
            return
        self.guard(self._remove, index, task, current)

    def _remove(self, index, task, current):
        self.removed.append((index, copy.deepcopy(task)))
        del self.config["tasks"][index]
        tasks = self.config["tasks"]
        self.selected = min(max(0, index), len(tasks) - 1) if current is task else tasks.index(current)
        self.mark_dirty()
        self.render_tasks()

    def undo_delete(self):
        index, task = self.removed[-1]
        if any(item["id"] == task["id"] for item in self.config["tasks"]):
            raise ConfigError("此任务 ID 已存在")
        self.removed.pop()
        self.selected = min(index, len(self.config["tasks"]))
        self.config["tasks"].insert(self.selected, task)
        self.mark_dirty()
        self.render_tasks()

    def test_task(self):
        task_id = self.v_id.get().strip()
        if self.dirty:
            try:
                self.save()
            except (ConfigError, OSError, ValueError) as exc:
                self.failure(exc)
                return
        self.tabs.select(self.records)
        self.start_run([task_id])

    # ---- 任务编辑区 ----

    def render_editor(self):
        clear(self.editor)
        self.combat_vars, self._flow_signature = {}, None
        task = self.current()
        if task is None:
            ttk.Label(self.editor, text="没有选中的任务", style="Muted.TLabel", padding=20).pack()
            return
        self.filling = True
        try:
            head = ttk.Frame(self.editor)
            head.pack(fill="x")
            ttk.Label(head, text=task["name"], style="Title.TLabel").pack(side="left")
            up = ttk.Button(head, text="上移", style="Compact.TButton", command=lambda: self.guard(self.move, -1),
                            state="normal" if self.selected else "disabled")
            down = ttk.Button(head, text="下移", style="Compact.TButton", command=lambda: self.guard(self.move, 1),
                              state="normal" if self.selected < len(self.config["tasks"]) - 1 else "disabled")
            up.pack(side="left", padx=(14, 0))
            down.pack(side="left", padx=(4, 0))
            self._identity_form(task)
            ttk.Label(self.editor, text="步骤列表", style="Heading.TLabel").pack(anchor="w", pady=(12, 4))
            self.step_list = ttk.Frame(self.editor)
            self.step_list.pack(fill="x")
            self._add_step_row()
            self.flow_options = ttk.Frame(self.editor)
            self.flow_options.pack(fill="x")
            holder = ttk.Frame(self.editor)
            holder.pack(fill="x", pady=4)
            ttk.Label(holder, text="编辑步骤 JSON", style="Heading.TLabel").pack(anchor="w")
            self.steps_text = Text(holder, height=10, font=("Consolas", 10), undo=True)
            self.steps_text.insert("1.0", labels.dumps(task["steps"]))
            self.steps_text.pack(fill="x", pady=(2, 0))
            hint(self, holder, "可组合游戏流程、图像识别、坐标点击等步骤；缺图可设 on_missing 为 fail、continue、skip_task、break_repeat。")
            watch(self.steps_text, self.render_steps)
            self.test_button = ttk.Button(self.editor, text="仅测试此任务", style="Primary.TButton",
                                          command=lambda: self.guard(self.test_task))
            self.test_button.pack(anchor="w", pady=(10, 4))
        finally:
            self.filling = False
        self.render_steps(dirty=False)

    def _identity_form(self, task):
        identity = group(self.editor, "名称、类型与日期", fill="x", pady=6)
        grid = ttk.Frame(identity)
        grid.pack(fill="x")
        grid.columnconfigure((0, 1), weight=1, uniform="identity")
        self.v_name, self.v_id = StringVar(value=task["name"]), StringVar(value=task["id"])
        self.v_kind = StringVar(value=labels.KIND_LABELS.get(task["kind"], "自定义"))
        for column, (text, variable) in enumerate((("名称", self.v_name), ("任务 ID", self.v_id))):
            holder = labeled(grid, text)
            holder.grid(row=0, column=column, sticky="nsew", padx=4, pady=3)
            watch(entry(holder, variable), self.mark_dirty)
        holder = ttk.Frame(identity)
        holder.pack(fill="x", padx=4, pady=3)
        ttk.Label(holder, text="执行日期规则（JSON）", style="Hint.TLabel").pack(anchor="w")
        self.schedule_text = Text(holder, height=5, font=("Consolas", 10), undo=True)
        self.schedule_text.insert("1.0", labels.dumps(task["schedule"]))
        self.schedule_text.pack(fill="x")
        watch(self.schedule_text, self.mark_dirty)
        holder = ttk.Frame(identity)
        holder.pack(fill="x", padx=4, pady=3)
        ttk.Label(holder, text="类型", style="Hint.TLabel").pack(anchor="w")
        choice(holder, self.v_kind, list(labels.KIND_LABELS.values())).bind("<<ComboboxSelected>>", lambda event: self.mark_dirty())
        hint(self, identity, "daily 匹配每天，weekdays 的 days 取 0–6（周一至周日），dates 可用 MM-DD，range 使用起止日期。")

    def _add_step_row(self):
        add = ttk.Frame(self.editor)
        add.pack(fill="x", pady=4)
        self.v_step_type, self.v_flow, self.v_value = StringVar(value="游戏流程"), StringVar(), StringVar()
        self.step_kind = ttk.Combobox(add, textvariable=self.v_step_type, values=list(labels.ADD_STEP_TYPES),
                                      state="readonly", width=9)
        self.step_kind.pack(side="left", fill="y")
        self.step_kind.bind("<<ComboboxSelected>>", self.show_step_input)
        ttk.Button(add, text="添加步骤", style="Compact.TButton", command=self.add_step).pack(side="right", padx=4)
        names = sorted(path.name for path in self.templates_dir.glob("*.png"))
        self.flow_box = ttk.Combobox(add, textvariable=self.v_flow, state="readonly", width=16,
                                     values=[labels.FLOW_NAMES[flow] + (f":{stage}" if stage else "")
                                             for flow, stage in labels.ADD_FLOWS])
        self.value_box = ttk.Combobox(add, textvariable=self.v_value, values=names, width=18)
        self.show_step_input()

    def show_step_input(self, event=None):
        """选“游戏流程”时出现流程下拉框，其他类型出现填模板名或数值的输入框。"""
        self.flow_box.pack_forget()
        self.value_box.pack_forget()
        box = self.flow_box if self.v_step_type.get() == "游戏流程" else self.value_box
        box.pack(side="left", padx=4, fill="x", expand=True)

    def add_step(self):
        kind = labels.key_of(labels.STEP_TYPES, self.v_step_type.get(), "游戏流程")
        try:
            if kind == "game_flow":
                flow, stage = labels.flow_choice(self.v_flow.get())
                value = f"{flow}:{stage}" if stage else flow
            else:
                value = self.v_value.get()
            step = labels.new_step(kind, value)
            steps = self.read_steps()
        except (ValueError, json.JSONDecodeError) as exc:
            self.failure(exc)
            return
        steps.append(step)
        self.write_steps(steps)
        self.v_value.set("")

    def read_steps(self) -> list[dict]:
        steps = json.loads(self.steps_text.get("1.0", "end-1c"))
        if not isinstance(steps, list):
            raise ValueError("步骤必须是 JSON 数组")
        return steps

    def write_steps(self, steps) -> None:
        self.steps_text.delete("1.0", "end")
        self.steps_text.insert("1.0", labels.dumps(steps))
        self.render_steps()

    def render_steps(self, dirty=True):
        """按步骤 JSON 重画步骤列表和战斗选项表单。dirty=False 用于刚打开任务时的初始化。"""
        if not self.editor_alive():
            return
        if dirty:
            self.mark_dirty()
        try:
            steps = self.read_steps()
        except ValueError as exc:
            clear(self.step_list)
            ttk.Label(self.step_list, text=f"JSON 格式错误，无法显示步骤：{exc}", style="Muted.TLabel", padding=4).pack()
            return
        clear(self.step_list)
        for index, step in enumerate(steps):
            if not isinstance(step, dict):
                continue
            row = ttk.Frame(self.step_list, padding=(6, 3))
            row.pack(fill="x", pady=1)
            ttk.Label(row, text=f"{index + 1}. {labels.step_label(step)}").pack(side="left", fill="x", expand=True)
            for text, delta in (("↑", -1), ("↓", 1), ("×", 0)):
                ttk.Button(row, text=text, width=2, style="Tiny.TButton",
                           command=lambda delta=delta, index=index: self.edit_step(index, delta)).pack(side="left", padx=1)
        if not steps:
            ttk.Label(self.step_list, text="暂无步骤", style="Muted.TLabel", padding=4).pack()
        self.render_flow_options(steps)

    def edit_step(self, index: int, delta: int):
        try:
            steps = self.read_steps()
            if delta:
                target = index + delta
                if 0 <= target < len(steps):
                    steps[index], steps[target] = steps[target], steps[index]
            else:
                steps.pop(index)
            self.write_steps(steps)
        except ValueError as exc:
            self.failure(exc)

    def render_flow_options(self, steps):
        bonuses = [(index, step) for index, step in enumerate(steps) if isinstance(step, dict) and step.get("type") == "game_flow"
                   and step.get("flow") in labels.BONUS_FLOWS]
        signature = [(index, step.get("flow"), labels.dumps(step.get("options"))) for index, step in bonuses]
        if signature == self._flow_signature:
            return
        self._flow_signature = signature
        clear(self.flow_options)
        self.combat_vars = {}  # 表单整体重画，连同它绑定的变量一起换掉
        for index, step in bonuses:
            try:
                self._combat_form(index, step)
            except (AttributeError, TypeError):
                # options、combat 或 weapons 还不是对象（JSON 正在改）：先不画表单，保存时会给出具体的错误。
                hint(self, self.flow_options, f"步骤 {index + 1} 的战斗选项不是对象，暂不显示表单；请在步骤 JSON 里改正。")

    def _combat_form(self, index: int, step: dict):
        task = self.current()
        options = step.get("options", {})
        combat = options.get("combat", {})
        shown = weapon_plan(combat)
        variables = self.combat_vars.setdefault(index, {"weapons": {}})
        panel = group(self.flow_options, f"步骤 {index + 1} · {labels.FLOW_NAMES[step['flow']]}", fill="x", pady=4)
        unlimited = task["id"] == "stamina_farm_after_presence"
        if step["flow"] == "stamina_farm" and not unlimited:
            variables["max_runs"] = StringVar(value=str(options.get("max_runs", 20)))
            holder = labeled(panel, "本阶段最多刷取（0 为不限）")
            holder.pack(fill="x", padx=4, pady=3)
            entry(holder, variables["max_runs"], width=10)
        text = "每场按普通体力用券。100 点起用双倍券，50–99 点普通刷取，低于 50 点停止。"
        text += {"bonus_double_stamina": "本项要求双倍体力至少 50 点，每次执行最多一场。",
                 "stamina_farm": "本项不限场次。" if unlimited else ""}.get(step["flow"], "")
        hint(self, panel, text)
        variables["mode"] = StringVar(value=labels.COMBAT_MODES.get(combat.get("mode", "move_shoot"), "移动并执行 A/B/C"))
        variables["hold_ms"] = StringVar(value=str(combat.get("hold_ms", 900)))
        variables["movement_ms"] = StringVar(value=str(combat.get("movement_ms", 6500)))
        # 战斗方式的选项文字最长，和两个数值挤在一行会被截断：单独占一行。
        holder = labeled(panel, "战斗方式")
        holder.pack(fill="x", padx=4, pady=2)
        choice(holder, variables["mode"], list(labels.COMBAT_MODES.values()), 20)
        row = ttk.Frame(panel)
        row.pack(fill="x", padx=4, pady=2)
        for text, variable in (("每次长按（毫秒）", variables["hold_ms"]), ("每轮移动/等待（毫秒）", variables["movement_ms"])):
            holder = labeled(row, text)
            holder.pack(side="left", padx=(0, 8))
            entry(holder, variable, 8)
        slots = ttk.Frame(panel)
        slots.pack(fill="x", padx=4, pady=2)
        for column, (slot, position) in enumerate(labels.SLOT_NAMES.items()):
            slots.columnconfigure(column, weight=1, uniform="slots")
            controls = variables["weapons"].setdefault(slot, {
                "mode": StringVar(value=labels.WEAPON_MODES.get(shown[slot]["mode"], "关闭")),
                "x": StringVar(value=str(shown[slot]["x"])), "y": StringVar(value=str(shown[slot]["y"]))})
            cell = ttk.Frame(slots)
            cell.grid(row=0, column=column, sticky="nsew", padx=(0, 8))
            holder = labeled(cell, f"射击 {slot} · {position}武器键")
            holder.pack(fill="x")
            choice(holder, controls["mode"], list(labels.WEAPON_MODES.values()))
            coords = ttk.Frame(cell)
            coords.pack(fill="x", pady=(4, 0))
            ttk.Label(coords, text="校准坐标", style="Hint.TLabel").pack(side="left", padx=(0, 4))
            for axis in ("x", "y"):
                ttk.Label(coords, text=axis.upper(), style="Hint.TLabel").pack(side="left", padx=(6, 0))
                ttk.Entry(coords, textvariable=controls[axis], width=6).pack(side="left", padx=(2, 0))
        hint(self, panel, "A/B/C 对应装备页从左到右的武器槽位，坐标基准为 1600×900。")
        changed = lambda _event=None: self.guard(self.render_steps)  # noqa: E731
        for widget in descendants(panel):
            if widget.winfo_class() == "TCombobox":
                widget.bind("<<ComboboxSelected>>", changed)
            elif widget.winfo_class() == "TEntry":
                watch(widget, changed, "<FocusOut>", "<Return>")

    def _pull_combat_forms(self, steps):
        """把战斗选项表单里填的内容写进步骤；有数字填错时恢复原值并报错。"""
        if not self.combat_vars or not self.editor_alive():
            return
        original = json.dumps(steps, ensure_ascii=False)

        def number(variable, default, low, high, text):
            try:
                value = int(variable.get())
            except ValueError:
                value = None
            if value is None or not low <= value <= high:
                variable.set(str(default))
                raise ConfigError(f"{text} 必须是 {low} 到 {high} 之间的整数")
            return value

        for index, variables in self.combat_vars.items():
            if index >= len(steps) or not isinstance(steps[index], dict):
                continue
            options = steps[index].setdefault("options", {})
            combat = options.setdefault("combat", {})
            plan = weapon_plan(combat)
            if "max_runs" in variables:
                options["max_runs"] = number(variables["max_runs"], options.get("max_runs", 20), 0, 30, "本阶段最多刷取")
            combat["mode"] = labels.key_of(labels.COMBAT_MODES, variables["mode"].get(), combat.get("mode", "move_shoot"))
            combat["hold_ms"] = number(variables["hold_ms"], combat.get("hold_ms", 900), 100, 20000, "每次长按")
            combat["movement_ms"] = number(variables["movement_ms"], combat.get("movement_ms", 6500), 100, 20000, "每轮移动/等待")
            combat["weapons"] = {
                slot: {"x": number(controls["x"], plan[slot]["x"], 0, 1600, f"射击 {slot} 的 X 坐标"),
                       "y": number(controls["y"], plan[slot]["y"], 0, 900, f"射击 {slot} 的 Y 坐标"),
                       "mode": labels.key_of(labels.WEAPON_MODES, controls["mode"].get(), plan[slot]["mode"])}
                for slot, controls in variables["weapons"].items()}
        if json.dumps(steps, ensure_ascii=False) != original:
            self.steps_text.delete("1.0", "end")
            self.steps_text.insert("1.0", labels.dumps(steps))

    # ---- 运行设置 ----

    def _build_settings(self):
        page = self.page("settings", "运行设置")
        execution = group(page, "任务执行", fill="x")
        grid = ttk.Frame(execution)
        grid.pack(fill="x")
        for column, key in enumerate(("daily_reset_at", "image_timeout")):
            self.settings_vars[("runtime", key)] = StringVar()
            holder = labeled(grid, SETTING_TEXT[("runtime", key)])
            holder.grid(row=0, column=column, sticky="nsew", padx=4, pady=3)
            entry(holder, self.settings_vars[("runtime", key)], width=10)
        flags = ttk.Frame(execution)
        flags.pack(fill="x", padx=4, pady=4)
        for section, key, text in FLAGS[:3]:
            self.settings_vars[(section, key)] = BooleanVar()
            ttk.Checkbutton(flags, text=text, variable=self.settings_vars[(section, key)]).pack(side="left", padx=(0, 18))
        hint(self, execution, "OCR 兼容模式：识别不到文字、或任务因此失败时勾选，速度会变慢。")
        device = group(page, "ADB 与模拟器", fill="x", pady=(10, 0))
        grid = ttk.Frame(device)
        grid.pack(fill="x")
        grid.columnconfigure((0, 1), weight=1, uniform="device")
        for section, key in GRID:
            self.settings_vars[(section, key)] = StringVar()
            holder = labeled(grid, SETTING_TEXT[(section, key)])
            holder.grid(row=GRID[(section, key)][0], column=GRID[(section, key)][1], sticky="nsew", padx=4, pady=3)
            entry(holder, self.settings_vars[(section, key)])
        holder = labeled(grid, "启动参数（每行一个）")
        holder.grid(row=3, column=0, sticky="nsew", padx=4, pady=3)
        self.args_text = Text(holder, height=3, font=("Consolas", 10), undo=True)
        self.args_text.pack(fill="x")
        watch(self.args_text, self.mark_dirty)
        self.settings_vars[FLAGS[3][:2]] = BooleanVar()
        cell = ttk.Frame(grid)
        cell.grid(row=2, column=1, rowspan=2, sticky="nsew", padx=4, pady=3)
        ttk.Checkbutton(cell, text=FLAGS[3][2], variable=self.settings_vars[FLAGS[3][:2]]).pack(anchor="w", pady=8)
        actions = ttk.Frame(device)
        actions.pack(fill="x", padx=4, pady=(6, 0))
        self.doctor_button = ttk.Button(actions, text="检测连接", command=self.doctor)
        self.doctor_button.pack(side="left")
        self.doctor_result = ttk.Label(actions, style="Muted.TLabel")
        self.doctor_result.pack(side="left", padx=(10, 0))
        for variable in self.settings_vars.values():
            variable.trace_add("write", lambda *_: self.mark_dirty())

    def show_settings(self):
        self.filling = True
        try:
            for (section, key), variable in self.settings_vars.items():
                variable.set(self.config[section][key])
            self.args_text.delete("1.0", "end")
            self.args_text.insert("1.0", "\n".join(self.config["emulator"]["arguments"]))
        finally:
            self.filling = False

    def collect_settings(self):
        for (section, key), variable in self.settings_vars.items():
            value = variable.get()
            if not isinstance(variable, BooleanVar):
                if key in NUMBERS:
                    try:
                        value = float(value)
                    except ValueError:
                        raise ConfigError(f"{SETTING_TEXT[(section, key)]} 必须是数字") from None
                    value = int(value) if value.is_integer() else value
                else:
                    value = value.strip()
            self.config[section][key] = value
        self.config["emulator"]["arguments"] = [line.strip() for line in self.args_text.get("1.0", "end-1c").splitlines()
                                                if line.strip()]

    def doctor(self):
        if self.dirty:
            try:
                self.save()
            except (ConfigError, OSError, ValueError) as exc:
                self.failure(exc)
                return

        def work():
            device = Device(self.saved_config()["emulator"])
            device.cancel = self.closing_event
            device.connect()
            installed = device.installed()
            return f"{device.serial} · {'×'.join(map(str, device.size()))} · 游戏" + ("已安装" if installed else "未安装"), installed

        self.busy += 1
        self.update_controls()
        self.background(work, self.doctor_done)

    def doctor_done(self, outcome):
        self.busy -= 1
        if isinstance(outcome, Exception):
            self.failure(outcome)
        else:
            self.doctor_result.configure(text=outcome[0])
            self.flash(outcome[0], error=not outcome[1])
        self.update_controls()

    # ---- 画面与模板 ----

    def _build_capture(self):
        page = self.page("capture_page", "画面与模板", scrollable=True)
        hint(self, page, "“裁剪模板”模式下拖动框选按钮，保存 PNG；“手动点击”模式下点画面可操作模拟器。"
             "请截取有辨识度的按钮区域，避开动态数字。")
        bar = ttk.Frame(page)
        bar.pack(fill="x", pady=(6, 8))
        self.capture_button = ttk.Button(bar, text="获取模拟器截图", style="Primary.TButton", command=self.capture)
        self.capture_button.pack(side="left")
        self.screen_mode = StringVar(value="crop")
        for value, text in (("crop", "裁剪模板"), ("tap", "手动点击")):
            ttk.Radiobutton(bar, text=text, value=value, variable=self.screen_mode, command=self.show_frame
                            ).pack(side="left", padx=(14, 0))
        self.record_tap = BooleanVar(value=False)
        ttk.Checkbutton(bar, text="记录点击到当前任务", variable=self.record_tap).pack(side="left", padx=(14, 0))
        self.canvas_size = (self.px(800), self.px(450))
        self.screen = Canvas(page, width=self.canvas_size[0], height=self.canvas_size[1], highlightthickness=0,
                             background="#182d27")
        self.screen.pack(fill="x")
        for event, handler in (("<ButtonPress-1>", self.press), ("<B1-Motion>", self.motion), ("<ButtonRelease-1>", self.release)):
            self.screen.bind(event, handler)
        self.selection_label = ttk.Label(page, text="尚未框选区域", style="Hint.TLabel")
        self.selection_label.pack(anchor="w", pady=(4, 0))
        row = ttk.Frame(page)
        row.pack(fill="x")
        self.template_name = StringVar()
        ttk.Entry(row, textvariable=self.template_name, width=28).pack(side="left")
        ttk.Button(row, text="保存模板", style="Compact.TButton", command=self.save_template).pack(side="left", padx=6)
        ttk.Label(page, text="已有模板", style="Heading.TLabel").pack(anchor="w", pady=(12, 4))
        self.template_list = ttk.Frame(page)
        self.template_list.pack(fill="x")
        self.show_frame()

    def capture(self):
        def work():
            device = Device(self.saved_config()["emulator"])
            device.cancel = self.closing_event
            device.connect()
            png = device.screen()
            with Image.open(io.BytesIO(png)) as image:
                return png, image.size, device.serial

        during_run = self.running
        self.busy += 1
        self.update_controls()
        self.background(work, lambda outcome: self.frame_captured(outcome, during_run))

    def frame_captured(self, outcome, during_run=False):
        self.busy -= 1
        if isinstance(outcome, Exception):
            self.failure(outcome)
        else:
            self.frame, self.selection = outcome, None
            self.frame_tappable = not during_run
            self.show_frame()
            self.flash(f"截图已更新：{outcome[1][0]}×{outcome[1][1]}")
        self.update_controls()

    def show_frame(self):
        self.screen.delete("all")
        self.photo = None
        canvas_width, canvas_height = self.canvas_size
        if self.frame is None:
            self.screen.create_text(canvas_width // 2, canvas_height // 2, fill="#d8e5dc", font=(FONT, 11),
                                    text="点击“获取模拟器截图”")
            self.selection_label.configure(text="尚未框选区域")
            return
        png, (width, height), _ = self.frame
        scale = min(canvas_width / width, canvas_height / height)
        shown = (max(1, round(width * scale)), max(1, round(height * scale)))
        self.shown = (shown[0], shown[1], (canvas_width - shown[0]) // 2, (canvas_height - shown[1]) // 2)
        with Image.open(io.BytesIO(png)) as image:
            self.photo = ImageTk.PhotoImage(image.resize(shown, Image.Resampling.LANCZOS))
        self.screen.create_image(self.shown[2], self.shown[3], image=self.photo, anchor="nw")
        self.screen.configure(cursor="crosshair" if self.screen_mode.get() == "crop" else "hand2")
        self.draw_selection()

    def ratio(self, event):
        width, height, left, top = self.shown
        return min(1.0, max(0.0, (event.x - left) / width)), min(1.0, max(0.0, (event.y - top) / height))

    def press(self, event):
        if self.frame is None or self.shown is None:
            return
        self.drag = self.ratio(event)
        if self.screen_mode.get() == "crop":
            self.selection = [*self.drag, *self.drag]
            self.draw_selection()

    def motion(self, event):
        if self.drag is not None and self.screen_mode.get() == "crop":
            self.selection = self._box(self.drag, self.ratio(event))
            self.draw_selection()

    def release(self, event):
        if self.drag is None:
            return
        start, self.drag = self.drag, None
        point = self.ratio(event)
        if self.screen_mode.get() == "tap":
            if self.free and self.frame_tappable and abs(point[0] - start[0]) < 0.02 and abs(point[1] - start[1]) < 0.02:
                self.manual_tap(*point)
            return
        self.selection = self._box(start, point)
        self.draw_selection()

    @staticmethod
    def _box(start, end):
        return [min(start[0], end[0]), min(start[1], end[1]), max(start[0], end[0]), max(start[1], end[1])]

    def draw_selection(self):
        self.screen.delete("selection")
        width, height = self.frame[1] if self.frame else (0, 0)
        if not self.selection or min(self.selection[2] - self.selection[0], self.selection[3] - self.selection[1]) * height < 2:
            self.selection_label.configure(text="尚未框选区域")
            return
        shown_width, shown_height, left, top = self.shown
        x1, y1, x2, y2 = self.selection
        self.screen.create_rectangle(left + x1 * shown_width, top + y1 * shown_height, left + x2 * shown_width,
                                     top + y2 * shown_height, outline="#6be1e9", fill="#6be1e9", stipple="gray25", width=2,
                                     tags="selection")
        self.selection_label.configure(
            text=f"已框选 {round((x2 - x1) * width)}×{round((y2 - y1) * height)} 像素")

    def manual_tap(self, x: float, y: float):
        frame, self.frame = self.frame, None  # 每张截图只能点一次

        def work():
            config = self.saved_config()
            with Runner(config, self.base, log=lambda *_: None).exclusive():  # 不和任务同时操作设备
                device = Device(config["emulator"])
                device.cancel = self.closing_event
                device.connect()
                if device.serial != frame[2] or device.size() != frame[1]:
                    raise RuntimeError("设备或画面尺寸已变化，请重新获取模拟器截图")
                width, height = frame[1]
                device.tap(min(width - 1, round(x * width)), min(height - 1, round(y * height)))

        self.busy += 1
        self.update_controls()
        self.background(work, lambda outcome: self.tap_done(outcome, x, y))

    def tap_done(self, outcome, x, y):
        self.busy -= 1
        if isinstance(outcome, Exception):
            self.failure(outcome)
        else:
            self.record_tap_step(x, y)
        self.update_controls()
        if not self.closing_event.is_set():
            self.root.after(600, self.capture)

    def record_tap_step(self, x, y):
        task = self.current()
        if not (self.record_tap.get() and task is not None and self.editor_alive()):
            self.flash("已点击模拟器")
            return
        try:
            self.apply_editor()
            steps = self.read_steps()
            steps.append({"type": "tap", "x": round(x, 4), "y": round(y, 4), "wait": 0.5})
            self.write_steps(steps)
        except (ConfigError, ValueError) as exc:
            self.failure(exc)
        else:
            self.flash(f"已点击，并记录到 {task['name']}")

    def save_template(self):
        name = self.template_name.get().strip()
        if self.frame is None or not self.selection:
            self.flash("请先获取模拟器截图并框选按钮", error=True)
            return
        if not name:
            self.flash("请填写模板名称", error=True)
            return
        name = name if name.lower().endswith(".png") else name + ".png"
        try:
            size = crop_template(self.frame[0], self.selection, template_path(self.templates_dir, name))
        except (VisionError, OSError) as exc:
            self.failure(exc)
            return
        self.flash(f"已保存 {name} · {size[0]}×{size[1]}")
        self.render_templates()

    def render_templates(self):
        if not hasattr(self, "template_list"):
            return
        clear(self.template_list)
        names = sorted(path.name for path in self.templates_dir.glob("*.png")) if self.templates_dir.is_dir() else []
        for name in names:
            ttk.Label(self.template_list, text=name, padding=(6, 2), borderwidth=1, relief="solid").pack(side="left", padx=3, pady=3)
        if not names:
            ttk.Label(self.template_list, text="暂无模板", style="Muted.TLabel").pack(anchor="w")
        if hasattr(self, "value_box") and self.value_box.winfo_exists():
            self.value_box.configure(values=names)

    # ---- 运行记录 ----

    def _build_records(self):
        page = self.page("records", "运行记录", scrollable=True)
        self.record_attention = ttk.Label(page, foreground=RED, wraplength=self.px(820), justify="left")
        self.record_attention.pack(fill="x")
        run = group(page, "上次运行", fill="x")
        self.record_head = ttk.Label(run, style="Last.TLabel")
        self.record_head.pack(anchor="w")
        self.record_overview = ttk.Label(run, style="Muted.TLabel", wraplength=self.px(820), justify="left")
        self.record_overview.pack(anchor="w")
        frame, self.result_tree = table(run, ("name", "status", "message"), ("任务", "结果", "说明"), (260, 90, 420), 7, self.px)
        frame.pack(fill="x", pady=(6, 0))
        self.not_run_label = ttk.Label(run, style="Heading.TLabel")
        self.not_run_table, self.not_run_tree = table(run, ("name", "status", "reason"), ("任务", "状态", "原因"),
                                                      (260, 120, 390), 3, self.px)
        self.json_button = ttk.Button(run, text="显示原始结果 JSON", style="Compact.TButton", command=self.toggle_json)
        self.json_button.pack(anchor="w", pady=(8, 0))
        self.result_json = Text(run, height=10, font=("Consolas", 10), wrap="none")
        logs = group(page, "运行日志", fill="x", pady=(10, 0))
        self.log_box = Text(logs, height=10, font=("Consolas", 10), background="#152b24", foreground="#e5eee6",
                            insertbackground="white", wrap="word", state="disabled")
        self.log_box.tag_configure("hint", foreground="#8fa89a")
        self.log_box.pack(fill="x")
        self.render_logs()
        self.reset_button = ttk.Button(page, text="重置今日执行记录", command=self.reset_today)
        self.reset_button.pack(anchor="w", pady=(12, 0))

    def render_result(self):
        result = self.result or self.last_result
        self.record_attention.configure(text=labels.attention_text(result))
        finished = (result.get("finished_at") or "").replace("T", " ") if result else ""
        failed = bool(result and result.get("status") == "failed")
        self.record_head.configure(text=f"上次运行：{labels.result_outcome(result)}" + (f" · {finished}" if finished else ""),
                                   foreground=RED if failed else GREEN)
        self.record_overview.configure(text=labels.result_summary(result))
        self.result_tree.delete(*self.result_tree.get_children())
        # 报告里的任务行可以只有 ID 没有名称（读取时就是这样校验的），显示时退回到 ID。
        for task in (result or {}).get("tasks", []):
            self.result_tree.insert("", "end", values=(task.get("name") or task.get("id"),
                                                       labels.TASK_LABELS.get(task["status"], task["status"]),
                                                       task.get("message", "")), tags=(TASK_TONES.get(task["status"], ""),))
        not_run = (result or {}).get("not_run", [])
        self.not_run_tree.delete(*self.not_run_tree.get_children())
        for row in not_run:
            self.not_run_tree.insert("", "end", values=(row.get("name") or row.get("id"),
                                                        labels.PLAN_LABELS.get(row["status"], row["status"]),
                                                        row.get("reason", "")))
        self.not_run_label.configure(text=f"未执行任务（{len(not_run)}）")
        # 没有未执行的任务时收起这一块，始终排在“显示原始结果”按钮前面。
        widgets = (self.not_run_label, self.not_run_table)
        for widget in widgets:
            widget.pack_forget()
        if not_run:
            self.not_run_label.pack(anchor="w", pady=(8, 2), before=self.json_button)
            self.not_run_table.pack(fill="x", before=self.json_button)
        self.result_json.configure(state="normal")
        self.result_json.delete("1.0", "end")
        self.result_json.insert("1.0", labels.dumps(result) if result else "null")
        self.result_json.configure(state="disabled")

    def toggle_json(self):
        self.json_shown = not self.json_shown
        if self.json_shown:
            self.result_json.pack(fill="x", pady=(4, 0))
            self.json_button.configure(text="收起原始结果 JSON")
        else:
            self.result_json.pack_forget()
            self.json_button.configure(text="显示原始结果 JSON")

    def reset_today(self):
        date = self.plan_date
        if not messagebox.askyesno("重置今日执行记录", f"重置 {date} 的执行记录？下次运行时可重新执行当天任务。", parent=self.root):
            return
        try:
            runner = Runner(self.saved_config(), self.base, log=lambda *_: None, now=self.now)
            if runner.today.isoformat() != date:
                raise RuntimeError("执行日期已变化，请查看最新计划后再重置")
            count = runner.reset_today()
        except (ConfigError, OSError, RuntimeError) as exc:
            self.failure(exc)
            return
        self.refresh_plan()
        self.flash(f"已重置 {count} 项任务" if count else "今天没有可重置的任务记录")

    # ---- 状态栏与关闭 ----

    def _build_status_bar(self):
        bar = ttk.Frame(self.root, padding=(12, 5))
        bar.pack(side="bottom", fill="x")
        self.status_label = ttk.Label(bar, style="Last.TLabel")
        self.status_label.pack(side="left")
        self.message_label = ttk.Label(bar, foreground=GREEN, wraplength=self.px(520), justify="left")
        self.message_label.pack(side="left", padx=(14, 0))
        self.save_button = ttk.Button(bar, text="保存更改", command=self.save_clicked)
        self.save_button.pack(side="right")
        self.save_state_label = ttk.Label(bar, style="Muted.TLabel")
        self.save_state_label.pack(side="right", padx=(0, 10))

    def update_controls(self):
        if not hasattr(self, "save_button"):
            return
        free, closing = self.free, self.closing_event.is_set()
        editable = self.config is not None and not self.running and not closing
        self.run_button.configure(text="保存并运行今日任务" if self.dirty else "运行今日任务",
                                  state="normal" if free else "disabled")
        self.stop_button.configure(state="normal" if self.running and not self.stopping else "disabled")
        self.save_button.configure(state="normal" if self.dirty and editable else "disabled")
        self.save_state_label.configure(text="配置载入中" if self.config is None else
                                        "有未保存的更改" if self.dirty else "配置已保存",
                                        foreground=RED if self.dirty else GRAY)
        attention = None if self.running else labels.attention_text(self.result or self.last_result)
        if closing or self.running:
            badge, color = ("正在关闭" if closing else "任务运行中"), AMBER
        else:
            badge, color = ("需要处理", RED) if attention else ("就绪", GREEN)
        self.status_label.configure(text="● " + badge, foreground=color)
        for button in (self.doctor_button, self.capture_button, self.reset_button):
            button.configure(state="normal" if free else "disabled")
        self.doctor_button.configure(text="保存并检测连接" if self.dirty else "检测连接")
        if hasattr(self, "test_button") and self.test_button.winfo_exists():
            self.test_button.configure(text="保存并测试此任务" if self.dirty else "仅测试此任务",
                                       state="normal" if free else "disabled")

    def begin_close(self, auto=False):
        if self.closing_event.is_set():
            return
        self.auto_closing = auto
        self.closing_event.set()
        if self.cancel is not None:
            self.cancel.set()
        self.render_home()
        self.finish_close()

    def finish_close(self):
        if self.running or self.busy:
            self.root.after(200, self.finish_close)
            return
        owned = [] if self.auto_closing else [device for device in self.owned if device.owns_live_emulator()]
        if owned:
            self.owned = []
            self.state_label.configure(text="● 正在关闭本工具启动的模拟器…", foreground=AMBER)
            self.background(lambda: [device.stop_emulator() for device in owned], lambda outcome: self.shutdown())
        else:
            self.shutdown()

    def shutdown(self):
        """关窗口前取消所有排队中的回调（状态刷新、提示消失等），免得它们在窗口消失后触发。"""
        for timer in self.root.tk.call("after", "info"):
            self.root.after_cancel(timer)
        self.root.destroy()
