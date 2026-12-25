"""Read-only views of task outcomes and the next scheduled plan."""
import tkinter as tk
from collections import Counter
from dataclasses import dataclass
from tkinter import font, ttk

from tiara.execution.reports import report_day
from tiara.runner import iter_reports


OUTCOMES = {
    "running": ("执行中", "#1556a5", "#eaf3ff"),
    "success": ("成功", "#11674e", "#ffffff"),
    "skipped": ("跳过", "#884a09", "#fff4dc"),
    "failed": ("失败", "#aa202c", "#ffebeb"),
    "cancelled": ("取消", "#6c4387", "#f6effc"),
    "unknown": ("待确认", "#744915", "#fff8e8"),
    "not_run": ("未执行", "#606875", "#f4f6f8"),
}
RUN_LABELS = {"success": "运行结束", "partial": "部分完成", "failed": "运行失败",
              "cancelled": "已取消", "nothing_to_do": "无待执行任务"}
PLAN_LABELS = {"completed": "今日已完成", "attempted": "今日已尝试",
               "disabled": "未启用", "outside_schedule": "日期未到"}


@dataclass(frozen=True)
class ResultRow:
    number: int
    name: str
    status: str
    time: str
    message: str
    plan: str = ""

    @property
    def executed(self):
        return self.status not in ("not_run", "unknown")


def recent_reports(directory, runtime, day, latest=None):
    reports = [latest] if latest else []
    for report in iter_reports(directory):
        if latest and latest.get("run_id") and report.get("run_id") == latest["run_id"]:
            continue
        if len(reports) >= 30 and report_day(report, runtime) != day:
            break
        reports.append(report)
    return reports


def report_title(report, day=None):
    stamp = report["finished_at"][:19].replace("T", " ")
    if day and stamp.startswith(day + " "):
        stamp = stamp[11:]
    mode = "单项运行" if report.get("mode") == "selected" else "日常"
    outcome = RUN_LABELS[report["status"]]
    return f"{stamp}   {mode}   {outcome}   执行 {len(report['tasks'])} 项"


def report_warning(report):
    attention = report.get("attention_required")
    if isinstance(attention, dict) and attention.get("message"):
        return str(attention["message"])
    if report.get("setup_error") or report.get("cleanup_error"):
        return str(report.get("setup_error") or report["cleanup_error"])
    return "日志写入失败，记录可能不完整" if report.get("log_errors") else ""


def task_key(row):
    return next((row[k] for k in ("task_id", "id") if isinstance(row.get(k), str) and row[k]), None)


def task_time(row):
    stamp = row.get("finished_at") or row.get("started_at")
    return stamp[11:19] if isinstance(stamp, str) else ""


def detail(row):
    message = str(row.get("message") or row.get("reason") or "")
    if row["status"] != "success":
        return message
    details = row.get("details") or row.get("result")
    if not isinstance(details, dict):
        return message or "执行完成"
    match details:
        case {"quick_battle": {"battles": n, "operations": times, "remaining_free": remaining}}:
            return f"完成 {n} 场，确认 {times} 次，剩余免费 {remaining} 次"
    if message and message != "完成":
        return message
    match details:
        case {"claim_login_rewards": {"claimed": n}}:
            return f"领取登录奖励 {n} 份"
        case {"claim_mail": {"claimed": True}}:
            return "已领取邮件附件"
        case {"claim_guild_daily": {"verification": str(text)}} if text:
            return text
        case {"refresh_resonance": {"before": before, "after": after}}:
            return f"免费刷新剩余次数 {before} → {after}"
        case {"steps": {"completed": done, "total": total}}:
            return f"完成 {done} / {total} 步"
    return "执行完成"


def run_rows(report, tasks):
    order = {task["id"]: i for i, task in enumerate(tasks)}
    rows = []
    for group in ("tasks", "not_run"):
        for row in report.get(group, []):
            key = task_key(row)
            index = row.get("task_index")
            if not isinstance(index, int):
                index = order.get(key, len(order) + len(rows))
            name = row.get("name") or key
            status = row["status"] if group == "tasks" else "not_run"
            rows.append(ResultRow(index + 1, name, status if status in OUTCOMES else "unknown",
                                  task_time(row), detail(row)))
    return sorted(rows, key=lambda row: row.number)


def today_rows(config, day, plan, completed, reports):
    # Only an actual execution can replace an earlier outcome for the same task.
    outcomes, omissions = {}, {}
    for report in reports:
        if report_day(report, config["runtime"]) != day:
            continue
        for row in report["tasks"]:
            outcomes.setdefault(task_key(row), row)
        for row in report.get("not_run", []):
            if row["status"] in ("not_started", "stopped_after_error"):
                omissions.setdefault(task_key(row), row)

    rows = {}
    for i, (task, preview) in enumerate(zip(config["tasks"], plan), start=1):
        key = task["id"]
        next_run = PLAN_LABELS.get(preview["status"], "每次运行" if task["frequency"] == "every_run" else "待执行")
        record = outcomes.get(key)
        if record:
            status = record["status"] if record["status"] in OUTCOMES else "unknown"
            stamp, message = task_time(record), detail(record)
        elif key in completed:
            status, stamp, message = "success", "", "今日已完成，缺少运行明细"
        elif preview["status"] == "attempted":
            status, stamp, message = "unknown", "", "今日已尝试，结果未确认"
        else:
            status, stamp = "not_run", ""
            message = detail(omissions[key]) if key in omissions else (
                "今日尚未执行" if preview["status"] == "pending" else preview["reason"])
        rows[key] = ResultRow(i, task["name"], status, stamp, message, next_run)
    return rows


class ResultTable(ttk.Frame):
    def __init__(self, parent, *, today=False):
        super().__init__(parent)
        self.rows = []
        self.filter = "all"
        self.buttons = {}
        filters = ttk.Frame(self)
        filters.pack(fill="x", pady=(0, 8))
        self.count_font = font.nametofont("TkDefaultFont").copy()
        self.count_font.configure(weight="bold")
        self.colors = {"all": ("全部", "#244657", "#ffffff"),
                       "executed": ("已执行", "#235976", "#edf5fa"), **OUTCOMES}
        for i, (key, (_, color, _)) in enumerate(self.colors.items()):
            button = tk.Button(filters, relief="flat", bd=0, pady=6, cursor="hand2", font=self.count_font,
                               activebackground=color, activeforeground="white",
                               command=lambda value=key: self.select(value))
            button.grid(row=0, column=i, sticky="ew", padx=(0, 3))
            self.buttons[key] = button

        self.note = ttk.Label(self, anchor="w", padding=(3, 5, 3, 0))
        self.note.pack(side="bottom", fill="x")
        self.bind("<Configure>", lambda e: self.note.configure(wraplength=max(e.width - 12, 100)))
        holder = ttk.Frame(self)
        holder.pack(expand=True, fill="both")
        holder.columnconfigure(0, weight=1)
        holder.rowconfigure(0, weight=1)
        unit = font.nametofont("TkDefaultFont").measure("任")
        columns = [("number", "序号", 3), ("name", "任务", 16), ("status", "最近结果" if today else "执行结果", 5),
                   ("time", "时间", 6), ("message", "结果详情 / 原因", 28)]
        if today:
            columns.append(("plan", "下次计划", 6))
        tree = self.tree = ttk.Treeview(holder, columns=[c[0] for c in columns], height=18,
                                        show="headings", selectmode="browse")
        for key, label, width in columns:
            stretch = key in ("name", "message")
            align = "w" if stretch else "center"
            tree.heading(key, text=label, anchor=align)
            minimum = {"name": 15, "message": 21}.get(key, width)
            tree.column(key, width=width * unit, minwidth=minimum * unit,
                        stretch=stretch, anchor=align)
        for key, (_, color, bg) in OUTCOMES.items():
            tree.tag_configure(key, foreground=color, background=bg)
        vertical = ttk.Scrollbar(holder, command=tree.yview)
        horizontal = ttk.Scrollbar(holder, command=tree.xview, orient="horizontal")

        def scroll_x(start, end):
            horizontal.set(start, end)
            if float(start) > 0 or float(end) < 1:
                horizontal.grid(row=1, column=0, sticky="ew")
            else:
                horizontal.grid_remove()

        tree.configure(xscrollcommand=scroll_x, yscrollcommand=vertical.set)
        tree.grid(row=0, column=0, sticky="nsew")
        vertical.grid(row=0, column=1, sticky="ns")
        tree.bind("<<TreeviewSelect>>", self._show_detail)

    def _show_detail(self, event=None):
        selected = self.tree.selection()
        if selected:
            row = self.rows[int(selected[0])]
            self.note.configure(text=f"{row.name}    {OUTCOMES[row.status][0]}    {row.message}")

    def select(self, key):
        self.filter = key
        self.render(self.rows)

    def render(self, rows, current=None):
        self.rows = list(rows)
        counts = Counter(row.status for row in self.rows)
        counts["all"] = len(self.rows)
        counts["executed"] = sum(row.executed for row in self.rows)
        if not counts[self.filter]:
            self.filter = "all"
        for i, (key, button) in enumerate(self.buttons.items()):
            visible = key not in ("unknown", "running") or counts[key] > 0
            button.master.columnconfigure(i, weight=int(visible), uniform="filters" if visible else "")
            if not visible:
                button.grid_remove()
                continue
            label, color, bg = self.colors[key]
            active = key == self.filter
            button.configure(text=f"{label}  {counts[key]}", bg=color if active else bg,
                             fg="white" if active else color, disabledforeground="#707880",
                             state="normal" if counts[key] else "disabled")
            button.grid()
        tree = self.tree
        tree.delete(*tree.get_children())
        self.note.configure(text="" if self.rows else "暂无记录")
        for i, row in enumerate(self.rows):
            if self.filter == "executed" and not row.executed:
                continue
            if self.filter not in ("all", "executed", row.status):
                continue
            values = (row.number, row.name, OUTCOMES[row.status][0], row.time or "—", row.message)
            if row.plan:
                values += (row.plan,)
            tree.insert("", "end", iid=str(i), values=values, tags=(row.status,))
            if row is current:
                tree.see(str(i))
