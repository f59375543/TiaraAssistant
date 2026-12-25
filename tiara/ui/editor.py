"""v1 editors stage changes until the whole configuration passes validation."""
import copy
import json
import tkinter as tk
from tkinter import messagebox, ttk
from tkinter.scrolledtext import ScrolledText

from tiara.config import FLOWS, FREQUENCIES, KINDS, STEP_TYPES, validate
from tiara.tasks.parsers import weapon_plan


STEP_NAMES = {
    "launch_game": "启动游戏", "game_flow": "游戏流程", "tap_image": "点击图像", "wait_image": "等待图像",
    "tap": "点击坐标", "swipe": "滑动", "key": "返回键", "sleep": "等待秒数", "screenshot": "保存截图",
    "repeat": "重复领取", "if_image": "图像条件",
}
FREQUENCY_NAMES = {"every_run": "每次运行", "once_per_day": "每天一次"}
COMBAT_NAMES = {"move_shoot": "移动并执行 A/B/C", "buttons": "原地执行 A/B/C（自动套）"}
SLOT_MODES = {"off": "关闭", "tap": "循环点按", "hold": "循环长按", "once": "仅进图一次"}
SLOT_NAMES = {"A": "左下", "B": "右下", "C": "右上"}
BATTLE_FLOWS = ("stamina_farm", "bonus_double_stamina")
SETTINGS = {
    "runtime": {"daily_reset_at": "任务日分界", "image_timeout": "图像超时（秒）", "template_dir": "模板目录",
                "run_dir": "日志目录", "stop_on_error": "失败后停止", "close_tool_after_run": "运行后关闭助手",
                "ocr_legacy_upscale": "OCR 兼容模式"},
    "emulator": {"adb_path": "ADB 路径", "serial": "设备地址", "package": "游戏包名",
                 "executable": "模拟器程序", "arguments": "启动参数", "launch_delay": "启动等待（秒）",
                 "stop_after_run": "运行后关闭本次启动的模拟器"},
}


def dumps(value):
    return json.dumps(value, ensure_ascii=False, indent=2)


def new_step(kind, value):
    step = {"type": kind}
    if kind == "game_flow":
        flow, _, stage = value.partition(":")
        step.update(flow=flow)
        if stage:
            step["options"] = {"stage": stage}
    elif kind in ("tap", "swipe"):
        keys = ("x", "y") if kind == "tap" else ("x1", "y1", "x2", "y2")
        coords = [float(v) for v in value.split(",")]
        if len(coords) != len(keys) or any(not 0 <= v <= 1 for v in coords):
            raise ValueError("坐标须为 0 到 1 之间的 " + ",".join(keys))
        step.update(zip(keys, coords))
        if kind == "swipe":
            step.update(duration_ms=400)
    elif kind == "sleep":
        step.update(seconds=float(value))
    elif kind == "key":
        step.update(code=4)
    elif kind == "launch_game":
        step.update(wait=20)
    elif kind == "screenshot":
        step.update(name=value or "manual")
    elif kind in ("tap_image", "wait_image", "if_image", "repeat"):
        if not value:
            raise ValueError("请填写模板名")
        if kind == "repeat":
            step.update(times=10, steps=[dict(type="tap_image", image=value, timeout=2,
                                             on_missing="break_repeat", wait=1)])
        elif kind == "if_image":
            step.update(image=value, then=[], **{"else": []})
        elif kind == "wait_image":
            step.update(image=value, timeout=20)
        else:
            step.update(image=value, timeout=8, wait=1)
    else:
        raise ValueError("未知步骤类型")
    return step


def edit_task(config, index, fields, steps, schedule):
    updated = copy.deepcopy(config)
    task = updated["tasks"][index]
    task.update(fields, steps=json.loads(steps), schedule=json.loads(schedule))
    validate(updated)
    return updated


def field(parent, row, title, value, choices=None):
    if isinstance(value, bool):
        var = tk.BooleanVar(parent, value=value)
        ttk.Checkbutton(parent, text=title, variable=var).grid(row=row, column=0, columnspan=2, sticky="w", pady=4)
        return var
    ttk.Label(parent, text=title).grid(row=row, column=0, sticky="w", padx=(0, 8), pady=4)
    var = tk.StringVar(parent, value=value)
    control = (ttk.Combobox(parent, textvariable=var, state="readonly", values=choices)
               if choices else ttk.Entry(parent, textvariable=var))
    control.grid(row=row, column=1, sticky="ew", pady=4)
    return var


def dialog(parent, title, save):
    window = tk.Toplevel(parent)
    window.withdraw()
    window.title(title)
    window.transient(parent)
    window.minsize(580, 380)
    window.geometry(f"{min(800, parent.winfo_screenwidth()-60)}x{min(640, parent.winfo_screenheight()-100)}")
    buttons = ttk.Frame(window, padding=(12, 6))
    buttons.pack(side="bottom", fill="x")
    def submit():
        try:
            save()
        except (ValueError, OSError, RuntimeError, TypeError, KeyError) as exc:
            messagebox.showerror(title, str(exc), parent=window)
        else:
            window.destroy()
    ttk.Button(buttons, text="保存", command=submit).pack(side="right")
    ttk.Button(buttons, text="取消", command=window.destroy).pack(side="right", padx=8)
    tabs = ttk.Notebook(window)
    tabs.pack(fill="both", expand=True, padx=12, pady=8)
    window.deiconify()
    window.grab_set()
    return tabs


def page(tabs, title):
    frame = ttk.Frame(tabs, padding=12)
    frame.columnconfigure(1, weight=1)
    tabs.add(frame, text=title)
    return frame


def task_dialog(parent, config, index, templates, commit):
    task = config["tasks"][index]
    def submit():
        sync_form()
        values = {k: var.get() for k, var in fields.items()}
        values["frequency"] = next(k for k in FREQUENCIES if FREQUENCY_NAMES[k] == values["frequency"])
        commit(edit_task(config, index, values, text.get("1.0", "end"), schedule.get("1.0", "end")), index)

    tabs = dialog(parent, task["name"], submit)
    identity = page(tabs, "任务")
    fields = {
        "name": field(identity, 0, "任务名", task["name"]),
        "id": field(identity, 1, "任务 ID", task["id"]),
        "kind": field(identity, 2, "类别", task["kind"], KINDS),
        "frequency": field(identity, 3, "频率", FREQUENCY_NAMES[task["frequency"]], list(FREQUENCY_NAMES.values())),
        "enabled": field(identity, 4, "启用", task["enabled"]),
    }
    if "required" in task:
        fields["required"] = field(identity, 5, "前置任务", task["required"])
    ttk.Label(identity, text="计划 JSON").grid(row=6, column=0, sticky="nw", pady=6)
    schedule = ScrolledText(identity, height=6, width=40, undo=True)
    schedule.grid(row=6, column=1, sticky="nsew", pady=6)
    identity.rowconfigure(6, weight=1)
    schedule.insert("1.0", dumps(task["schedule"]))

    editor = page(tabs, "执行步骤")
    controls = ttk.Frame(editor)
    controls.pack(fill="x", pady=(0, 8))
    kind = ttk.Combobox(controls, state="readonly", values=[STEP_NAMES[k] for k in STEP_TYPES], width=14)
    kind.pack(side="left")
    value = ttk.Combobox(controls)
    ttk.Button(controls, text="添加步骤", command=lambda: change_steps("append")).pack(side="right")
    value.pack(side="left", fill="x", expand=True, padx=6)
    order = ttk.Frame(editor)
    order.pack(fill="x", pady=(0, 8))
    steps_list = tk.Listbox(order, height=4, exportselection=False, activestyle="none")
    scroll = ttk.Scrollbar(order, command=steps_list.yview)
    steps_list.configure(yscrollcommand=scroll.set)
    steps_list.pack(side="left", fill="both", expand=True)
    scroll.pack(side="left", fill="y")
    for label, delta in (("上移", -1), ("下移", 1), ("删除步骤", 0)):
        ttk.Button(order, text=label, command=lambda d=delta: change_steps(d)).pack(side="left", padx=(6, 0))
    text = ScrolledText(editor, undo=True, width=50, height=12, wrap="none")
    text.pack(fill="both", expand=True)
    text.insert("1.0", dumps(task["steps"]))

    def change_kind(event=None):
        selected = STEP_TYPES[kind.current()]
        choices = templates
        if selected == "game_flow":
            choices = [s for s in FLOWS if s != "quick_battle"] + ["quick_battle:使魔的爱", "quick_battle:虚轴之庭"]
        defaults = {"swipe": "0.5,0.8,0.5,0.2", "tap": "0.5,0.5", "sleep": "1", "game_flow": FLOWS[0]}
        value.configure(values=choices if selected in ("game_flow", "tap_image", "wait_image", "repeat", "if_image") else ())
        value.set(defaults.get(selected, ""))
    def read_steps():
        steps = json.loads(text.get("1.0", "end"))
        if not isinstance(steps, list) or any(not isinstance(s, dict) for s in steps):
            raise ValueError("步骤必须为对象数组")
        return steps

    def show_steps(steps, selected):
        steps_list.delete(0, "end")
        for i, step in enumerate(steps):
            name = STEP_NAMES.get(str(step.get("type")), "未知步骤")
            extra = step.get("flow") or step.get("image") or step.get("name") or ""
            steps_list.insert("end", f"{i+1}. {name}  {extra}")
        if steps:
            selected = min(selected, len(steps)-1)
            steps_list.selection_set(selected)
            steps_list.see(selected)

    def change_steps(delta):
        try:
            steps = read_steps()
            if delta == "append":
                selected = len(steps)
                steps.append(new_step(STEP_TYPES[kind.current()], value.get().strip()))
            elif steps_list.curselection():
                selected = steps_list.curselection()[0]
                if selected >= len(steps) or not 0 <= selected + delta < len(steps):
                    return
                if delta:
                    steps.insert(selected + delta, steps.pop(selected))
                    selected += delta
                else:
                    steps.pop(selected)
            else:
                return
            text.delete("1.0", "end")
            text.insert("1.0", dumps(steps))
            show_steps(steps, selected)
            refresh_forms()
        except ValueError as exc:
            messagebox.showerror("执行步骤", str(exc), parent=tabs)

    # JSON is the draft. Flush the active form before exposing another view.
    forms = {}
    active = None
    def sync_form():
        if active in forms:
            forms[active]()

    def refresh_forms(event=None):
        if event and not text.edit_modified():
            return
        text.edit_modified(False)
        if tabs.select() not in (str(editor), str(identity)) and event:
            return
        for name in forms:
            tabs.nametowidget(name).destroy()
        forms.clear()
        try:
            steps = read_steps()
        except ValueError:
            steps_list.delete(0, "end")
            return
        show_steps(steps, next(iter(steps_list.curselection()), 0))
        for i, step in enumerate(steps):
            if step.get("type") != "game_flow" or step.get("flow") not in BATTLE_FLOWS:
                continue
            form = page(tabs, f"战斗参数 {i+1}")
            try:
                forms[str(form)] = combat_fields(form, text, i, step, task["id"])
            except (AttributeError, TypeError, KeyError):
                # Partly edited JSON is validated when the task is saved.
                form.destroy()

    def switch_tab(event):
        nonlocal active
        if tabs.select() == active:
            return
        try:
            sync_form()
        except (ValueError, TypeError) as exc:
            tabs.select(active)
            messagebox.showerror("战斗参数", str(exc), parent=tabs)
            return
        active = tabs.select()

    kind.bind("<<ComboboxSelected>>", change_kind)
    kind.current(STEP_TYPES.index("game_flow"))
    change_kind()
    refresh_forms()
    text.bind("<<Modified>>", refresh_forms)
    tabs.bind("<<NotebookTabChanged>>", switch_tab)


def combat_fields(form, text, index, step, task_id):
    opts = step.get("options", {})
    combat = opts.get("combat", {})
    controls = {}
    if step["flow"] == "stamina_farm" and task_id != "stamina_farm_after_presence":
        controls["max_runs"] = field(form, 0, "场次上限（0 为不限）", opts.get("max_runs", 20))
    controls["mode"] = field(form, 1, "战斗方式", COMBAT_NAMES[combat.get("mode", "move_shoot")],
                             list(COMBAT_NAMES.values()))
    for row, (key, label, default) in enumerate((("movement_ms", "移动（毫秒）", 6500),
                                                  ("hold_ms", "长按（毫秒）", 900),
                                                  ("max_cycles", "最大循环次数", 24)), 2):
        controls[key] = field(form, row, label, combat.get(key, default))
    slots = ttk.LabelFrame(form, text="按键校准（1600 × 900）", padding=8)
    slots.grid(row=5, column=0, columnspan=2, sticky="ew", pady=(8, 0))
    slots.columnconfigure(1, weight=1)
    for column, label in enumerate(("按键", "方式", "X", "Y")):
        ttk.Label(slots, text=label).grid(row=0, column=column, sticky="w", padx=5)
    for row, (slot, plan) in enumerate(weapon_plan(combat).items(), 1):
        ttk.Label(slots, text=f"{slot} · {SLOT_NAMES[slot]}").grid(row=row, column=0, sticky="w", padx=5)
        mode = controls[slot, "mode"] = tk.StringVar(slots, value=SLOT_MODES[plan["mode"]])
        ttk.Combobox(slots, state="readonly", values=list(SLOT_MODES.values()), textvariable=mode,
                     width=12).grid(row=row, column=1, sticky="ew", padx=5, pady=3)
        for column, axis in enumerate(("x", "y"), 2):
            var = controls[slot, axis] = tk.StringVar(slots, value=plan[axis])
            ttk.Entry(slots, width=7, textvariable=var).grid(row=row, column=column, padx=5)
    original = {k: v.get() for k, v in controls.items()}
    def apply():
        changed = {k: v.get() for k, v in controls.items() if v.get() != original[k]}
        if not changed:
            return
        steps = json.loads(text.get("1.0", "end"))
        if (not isinstance(steps, list) or index >= len(steps) or not isinstance(steps[index], dict)
                or steps[index].get("flow") != step["flow"]):
            raise ValueError("步骤顺序已改变，请核对战斗参数")
        options = steps[index].setdefault("options", {})
        for k, value in changed.items():
            if k == "max_runs":
                options[k] = int(value)
            elif isinstance(k, tuple):
                slot, key = k
                current = options.setdefault("combat", {})
                if "weapons" not in current:
                    current["weapons"] = weapon_plan(current)
                buttons = current["weapons"]
                if slot not in buttons:
                    buttons[slot] = weapon_plan(current)[slot]
                buttons[slot][key] = (next(m for m, label in SLOT_MODES.items() if label == value)
                                      if key == "mode" else int(value))
            elif k == "mode":
                options.setdefault("combat", {})[k] = next(m for m, label in COMBAT_NAMES.items() if label == value)
            else:
                options.setdefault("combat", {})[k] = int(value)
        text.delete("1.0", "end")
        text.insert("1.0", dumps(steps))
        original.update(changed)
    return apply


def settings_dialog(parent, config, commit):
    variables = {}
    def submit():
        updated = copy.deepcopy(config)
        for (section, key), var in variables.items():
            value = var.get()
            if key in ("image_timeout", "launch_delay"):
                value = float(value)
                if value.is_integer():
                    value = int(value)
            elif key == "arguments":
                value = json.loads(value)
            updated[section][key] = value
        validate(updated)
        commit(updated)
    tabs = dialog(parent, "设置", submit)
    for section, title in (("runtime", "执行设置"), ("emulator", "ADB 与模拟器")):
        panel = page(tabs, title)
        for row, (key, label) in enumerate(SETTINGS[section].items()):
            value = config[section][key]
            if key == "arguments":
                value = json.dumps(value, ensure_ascii=False)
                label += " JSON"
            variables[section, key] = field(panel, row, label, value)
