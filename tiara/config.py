"""配置读写与校验、日期规则、内置任务预设。

配置格式与原程序保存后的格式相同（version=1，emulator / runtime / tasks 三节），可以直接读取
原程序的 config.json。旧配置里的 notifications 等其他节在读取时忽略，保存时不再写出。
"""
from __future__ import annotations

import copy
import json
import re
from datetime import date, datetime, timedelta
from pathlib import Path

ID_PATTERN = re.compile(r"^[a-zA-Z][a-zA-Z0-9_-]*$")
STEP_TYPES = ("launch_game", "wait_image", "tap_image", "tap", "swipe", "key", "sleep", "screenshot", "repeat",
              "if_image", "game_flow")
FLOWS = ("enter_game", "dismiss_login_popups", "claim_login_rewards", "claim_mail", "claim_guild_daily",
         "refresh_resonance", "free_gift", "quick_battle", "stamina_farm", "expeditions", "claim_presence",
         "claim_weekly", "bonus_double_stamina")
KINDS = ("daily", "event", "birthday", "custom")
FREQUENCIES = ("every_run", "once_per_day")
ON_MISSING = ("fail", "continue", "skip_task", "break_repeat")
COMBAT_MODES = ("move_shoot", "buttons")
WEAPON_MODES = ("off", "tap", "hold", "once")
EMULATOR_FIELDS = ("adb_path", "serial", "executable", "arguments", "launch_delay", "stop_after_run", "package")
RUNTIME_FIELDS = ("template_dir", "run_dir", "image_timeout", "stop_on_error", "close_tool_after_run", "ocr_legacy_upscale",
                  "daily_reset_at")
CLOCK_PATTERN = r"(?:[01]\d|2[0-3]):[0-5]\d"
# 启动游戏后的固定等待：enter_game 自己会等到首页出现，这里只覆盖第一帧可读之前的时间（v2026.11.27 及之前是 20 秒）。
LAUNCH_WAIT = 5
# 点了“开战”之后、进入战斗输入循环之前的等待：战斗循环自己会等到战斗画面（v2026.11.27 及之前是 8 秒）。
LOAD_WAIT = 4
DEFAULT_LAUNCH_STEPS = [{"type": "launch_game", "wait": LAUNCH_WAIT}, {"type": "game_flow", "flow": "enter_game"}]
LEGACY_LAUNCH_STEPS = [{"type": "launch_game", "wait": 20}, {"type": "game_flow", "flow": "enter_game"}]


class ConfigError(ValueError):
    pass


# ---- 内置任务预设：来自原程序的实测数据 ----

WEAPON_SLOTS = {"A": (1255, 790), "B": (1480, 790), "C": (1480, 565)}


def _weapons() -> dict:
    """三个武器槽的按键：左下、右下关闭，右上循环点按。"""
    return {slot: {"x": x, "y": y, "mode": "tap" if slot == "C" else "off"} for slot, (x, y) in WEAPON_SLOTS.items()}


def _bonus_combat() -> dict:
    return {"mode": "move_shoot", "hold_ms": 900, "movement_ms": 6500, "max_cycles": 24, "weapons": _weapons()}


def _flow(flow: str, **options) -> dict:
    return {"type": "game_flow", "flow": flow, "options": options} if options else {"type": "game_flow", "flow": flow}


PRESETS = [
    {"id": "launch", "name": "启动崩坏2", "kind": "daily", "enabled": True, "schedule": {"type": "daily"},
     "steps": DEFAULT_LAUNCH_STEPS, "required": True, "frequency": "every_run"},
    {"id": "signin", "name": "签到、连登与生日奖励", "kind": "daily", "enabled": True, "schedule": {"type": "daily"},
     "steps": [_flow("claim_login_rewards")], "frequency": "every_run"},
    {"id": "dismiss_popups", "name": "关闭登录弹窗", "kind": "daily", "enabled": False, "schedule": {"type": "daily"},
     "steps": [_flow("dismiss_login_popups")], "frequency": "every_run"},
    {"id": "mail", "name": "领取邮件", "kind": "daily", "enabled": False, "schedule": {"type": "daily"},
     "steps": [_flow("claim_mail")], "frequency": "once_per_day"},
    {"id": "guild_daily", "name": "领取社团每日奖励", "kind": "daily", "enabled": True, "schedule": {"type": "daily"},
     "steps": [_flow("claim_guild_daily")], "frequency": "once_per_day"},
    {"id": "resonance_refresh", "name": "崩坏屋共鸣屋免费刷新", "kind": "daily", "enabled": True, "schedule": {"type": "daily"},
     "steps": [_flow("refresh_resonance")], "frequency": "once_per_day"},
    {"id": "free_gift", "name": "领取零时馈礼", "kind": "daily", "enabled": True, "schedule": {"type": "daily"},
     "steps": [_flow("free_gift")], "frequency": "once_per_day"},
    {"id": "familiar_love", "name": "使魔的爱快捷战斗", "kind": "daily", "enabled": True, "schedule": {"type": "daily"},
     "steps": [_flow("quick_battle", stage="使魔的爱")], "frequency": "once_per_day"},
    {"id": "axis_garden", "name": "虚轴之庭快捷战斗", "kind": "daily", "enabled": True, "schedule": {"type": "daily"},
     "steps": [_flow("quick_battle", stage="虚轴之庭")], "frequency": "once_per_day"},
    {"id": "expeditions", "name": "使魔探险领取与派遣", "kind": "daily", "enabled": True, "schedule": {"type": "daily"},
     "steps": [_flow("expeditions")], "frequency": "every_run"},
    {"id": "stamina_farm", "name": "日常体力本刷 BONUS", "kind": "daily", "enabled": True, "schedule": {"type": "daily"},
     "steps": [_flow("stamina_farm", first_clear="auto", max_runs=20, combat=_bonus_combat())],
     "frequency": "once_per_day"},
    {"id": "bonus_double_stamina", "name": "双倍体力额外 BONUS", "kind": "daily", "enabled": True,
     "schedule": {"type": "daily"},
     "steps": [_flow("bonus_double_stamina", combat={"weapons": _weapons()})], "frequency": "once_per_day"},
    {"id": "presence", "name": "领取存在感奖励", "kind": "daily", "enabled": True, "schedule": {"type": "daily"},
     "steps": [_flow("claim_presence")], "frequency": "every_run"},
    {"id": "weekly_rewards", "name": "领取每周奖励", "kind": "daily", "enabled": True, "schedule": {"type": "daily"},
     "steps": [_flow("claim_weekly")], "frequency": "once_per_day"},
    {"id": "stamina_farm_after_presence", "name": "领取奖励后刷 BONUS", "kind": "daily", "enabled": True,
     "schedule": {"type": "daily"},
     "steps": [_flow("stamina_farm", first_clear=False, max_runs=0, combat=_bonus_combat())],
     "frequency": "every_run"},
    {"id": "daily_rewards", "name": "BONUS 后再次领取存在感奖励", "kind": "daily", "enabled": True,
     "schedule": {"type": "daily"}, "steps": [_flow("claim_presence")], "frequency": "once_per_day"},
    {"id": "festival_event", "name": "节日活动奖励", "kind": "event", "enabled": False,
     "schedule": {"type": "range", "start": "2099-01-01", "end": "2099-01-07"},
     "steps": [{"type": "wait_image", "image": "home.png", "timeout": 30},
               {"type": "tap_image", "image": "event_entry.png", "on_missing": "skip_task", "timeout": 3},
               {"type": "repeat", "times": 10,
                "steps": [{"type": "tap_image", "image": "event_claim.png", "timeout": 2,
                           "on_missing": "break_repeat", "wait": 1}]},
               {"type": "key", "code": 4}],
     "frequency": "once_per_day"},
]


def task_presets() -> list[dict]:
    """添加到任务列表时使用的预设：除节日活动外默认启用。"""
    tasks = copy.deepcopy(PRESETS)
    for task in tasks:
        task["enabled"] = task["id"] != "festival_event"
    return tasks


def default_config() -> dict:
    return {
        "version": 1,
        "emulator": {"adb_path": "builtin", "serial": "auto", "executable": "", "arguments": [],
                     "launch_delay": 10, "stop_after_run": False, "package": "com.miHoYo.HSoDv2BiliBiliRelease"},
        "runtime": {"template_dir": "templates", "run_dir": "logs", "image_timeout": 12, "stop_on_error": False,
                    "close_tool_after_run": False, "ocr_legacy_upscale": False, "daily_reset_at": "04:00"},
        "tasks": copy.deepcopy(PRESETS),
    }


# ---- 读写 ----

def load_config(path: str | Path) -> dict:
    path = Path(path)
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise ConfigError(f"无法读取配置 {path}: {exc}") from exc
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except UnicodeDecodeError as exc:
        raise ConfigError(f"配置文件 {path} 需要使用 UTF-8 编码") from exc
    except json.JSONDecodeError as exc:
        raise ConfigError(f"无法读取配置 {path}: {exc}") from exc
    validate(data)
    return normalize(data)


def normalize(data: dict) -> dict:
    """补齐默认值，只保留当前格式的设置项。任务里的内容原样保留，只有一处例外：
    启动任务如果还是 v2026.11.27 的默认步骤（固定等 20 秒），换成现在的 5 秒——enter_game 本来就会等到首页出现。"""
    emulator = {key: data.get("emulator", {}).get(key, default) for key, default in (
        ("adb_path", "builtin"), ("serial", "auto"), ("executable", ""), ("arguments", []),
        ("launch_delay", 10), ("stop_after_run", False), ("package", ""))}
    runtime = {key: data.get("runtime", {}).get(key, default) for key, default in (
        ("template_dir", "templates"), ("run_dir", "logs"), ("image_timeout", 12), ("stop_on_error", False),
        ("close_tool_after_run", False), ("ocr_legacy_upscale", False), ("daily_reset_at", "00:00"))}
    tasks = []
    for task in data["tasks"]:
        if isinstance(task, dict) and task.get("id") == "launch" and task.get("steps") in (DEFAULT_LAUNCH_STEPS, LEGACY_LAUNCH_STEPS):
            # 启动任务失败后，后面的任务都无从谈起。
            task = dict(task, required=task.get("required", True))
            if task["steps"] == LEGACY_LAUNCH_STEPS:
                task["steps"] = copy.deepcopy(DEFAULT_LAUNCH_STEPS)
        tasks.append(task)
    return {"version": 1, "emulator": emulator, "runtime": runtime, "tasks": tasks}


def save_config(path: str | Path, data: dict) -> None:
    data = normalize(copy.deepcopy(data))
    validate(data)
    path = Path(path).resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


# ---- 校验：只认当前格式 ----

def _number(value, low: float, high: float, where: str, name: str, integer: bool = False) -> None:
    types = (int,) if integer else (int, float)
    if type(value) not in types or not low <= value <= high:
        unit = "整数" if integer else "数值"
        raise ConfigError(f"{where}.{name} 必须是 {low} 到 {high} 之间的{unit}")


def _text(value, where: str, name: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{where}.{name} 必须是非空字符串")


def _clock(value, where: str, name: str) -> None:
    if not isinstance(value, str) or not re.fullmatch(CLOCK_PATTERN, value):
        raise ConfigError(f"{where}.{name} 必须是 HH:MM")


def validate(data) -> None:
    if not isinstance(data, dict) or data.get("version") != 1:
        raise ConfigError("配置必须是 version=1 的 JSON 对象")
    emulator = data.get("emulator")
    if not isinstance(emulator, dict):
        raise ConfigError("缺少 emulator 配置")
    for field in ("adb_path", "serial", "package"):
        _text(emulator.get(field), "emulator", field)
    if not isinstance(emulator.get("executable", ""), str):
        raise ConfigError("emulator.executable 必须是字符串")
    arguments = emulator.get("arguments", [])
    if not isinstance(arguments, list) or not all(isinstance(argument, str) for argument in arguments):
        raise ConfigError("emulator.arguments 必须是字符串数组")
    if type(emulator.get("stop_after_run", False)) is not bool:
        raise ConfigError("emulator.stop_after_run 必须是布尔值")
    _number(emulator.get("launch_delay", 10), 0, 300, "emulator", "launch_delay")
    runtime = data.get("runtime", {})
    if not isinstance(runtime, dict):
        raise ConfigError("runtime 必须是对象")
    for flag in ("close_tool_after_run", "stop_on_error", "ocr_legacy_upscale"):
        if type(runtime.get(flag, False)) is not bool:
            raise ConfigError(f"runtime.{flag} 必须是布尔值")
    for field in ("template_dir", "run_dir"):
        if field in runtime:
            _text(runtime[field], "runtime", field)
    _number(runtime.get("image_timeout", 12), 0, 300, "runtime", "image_timeout")
    _clock(runtime.get("daily_reset_at", "00:00"), "runtime", "daily_reset_at")
    tasks = data.get("tasks")
    if not isinstance(tasks, list):
        raise ConfigError("tasks 必须是数组")
    ids: dict[str, str] = {}
    for index, task in enumerate(tasks):
        where = f"tasks[{index}]"
        if not isinstance(task, dict):
            raise ConfigError(f"{where} 必须是对象")
        task_id = task.get("id")
        if not isinstance(task_id, str) or not ID_PATTERN.fullmatch(task_id):
            raise ConfigError(f"{where}.id 只能包含英文字母、数字、_、-，且以字母开头")
        # 尝试记录以任务 ID 命名文件，Windows 上不区分大小写。
        if task_id.casefold() in ids:
            raise ConfigError(f"任务 ID 重复（不区分大小写）: {ids[task_id.casefold()]} / {task_id}")
        ids[task_id.casefold()] = task_id
        _text(task.get("name"), where, "name")
        if type(task.get("enabled")) is not bool:
            raise ConfigError(f"{where}.enabled 必须是布尔值")
        if task.get("kind") not in KINDS:
            raise ConfigError(f"{where}.kind 必须是 daily、event、birthday 或 custom")
        if task.get("frequency") not in FREQUENCIES:
            raise ConfigError(f"{where}.frequency 必须是 every_run 或 once_per_day")
        if "required" in task and type(task["required"]) is not bool:
            raise ConfigError(f"{where}.required 必须是布尔值")
        _validate_schedule(task.get("schedule"), where + ".schedule")
        _validate_steps(task.get("steps"), where + ".steps")


def _validate_schedule(schedule, where: str) -> None:
    if not isinstance(schedule, dict) or schedule.get("type") not in ("daily", "weekdays", "dates", "range"):
        raise ConfigError(f"{where}.type 必须是 daily、weekdays、dates 或 range")
    kind = schedule["type"]
    if kind == "weekdays":
        days = schedule.get("days")
        if not isinstance(days, list) or not days or any(type(day) is not int or not 0 <= day <= 6 for day in days):
            raise ConfigError(f"{where}.days 必须是 0-6 的数组，周一为 0")
    if kind == "dates":
        dates = schedule.get("dates")
        if not isinstance(dates, list) or not dates or not all(_valid_date(value) for value in dates):
            raise ConfigError(f"{where}.dates 必须是 YYYY-MM-DD 或 MM-DD 数组")
    if kind == "range":
        try:
            start, end = date.fromisoformat(schedule["start"]), date.fromisoformat(schedule["end"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ConfigError(f"{where} 范围日期格式应为 YYYY-MM-DD") from exc
        if start > end:
            raise ConfigError(f"{where}.start 不能晚于 end")


def _valid_date(value) -> bool:
    if not isinstance(value, str):
        return False
    try:
        if re.fullmatch(r"\d{2}-\d{2}", value):
            date.fromisoformat("2000-" + value)
        elif re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            date.fromisoformat(value)
        else:
            return False
    except ValueError:
        return False
    return True


def _validate_steps(steps, where: str, *, in_repeat: bool = False) -> None:
    if not isinstance(steps, list):
        raise ConfigError(f"{where} 必须是数组")
    for index, step in enumerate(steps):
        if not isinstance(step, dict) or step.get("type") not in STEP_TYPES:
            raise ConfigError(f"{where}[{index}].type 无效")
        _validate_step(step, f"{where}[{index}]", in_repeat)


def _validate_step(step: dict, where: str, in_repeat: bool) -> None:
    kind = step["type"]
    for field in ("wait", "timeout"):
        if field in step:
            _number(step[field], 0, 3600, where, field)
    if kind == "game_flow":
        _validate_flow(step, where)
    elif kind in ("wait_image", "tap_image", "if_image"):
        image = step.get("image")
        if not isinstance(image, str) or Path(image).name != image or Path(image).suffix.lower() != ".png":
            raise ConfigError(f"{where}.image 必须是 PNG 文件名")
        _number(step.get("threshold", 0.88), 0, 1, where, "threshold")
        region = step.get("region", [0, 0, 1, 1])
        if (not isinstance(region, list) or len(region) != 4
                or any(type(v) not in (int, float) or not 0 <= v <= 1 for v in region)
                or region[0] >= region[2] or region[1] >= region[3]):
            raise ConfigError(f"{where}.region 必须是 [左, 上, 右, 下] 的比例坐标")
        if step.get("on_missing", "fail") not in ON_MISSING:
            raise ConfigError(f"{where}.on_missing 必须是 fail、continue、skip_task 或 break_repeat")
        if step.get("on_missing") == "break_repeat" and (not in_repeat or kind == "if_image"):
            raise ConfigError(f"{where}.on_missing 的 break_repeat 只适用于循环内的等待或点击图像步骤")
        if kind == "if_image":
            _validate_steps(step.get("then", []), where + ".then", in_repeat=in_repeat)
            _validate_steps(step.get("else", []), where + ".else", in_repeat=in_repeat)
    elif kind in ("tap", "swipe"):
        keys = ("x", "y") if kind == "tap" else ("x1", "y1", "x2", "y2")
        for key in keys:
            _number(step.get(key), 0, 1, where, key)
        if kind == "swipe":
            _number(step.get("duration_ms", 400), 0, 3600_000, where, "duration_ms", integer=True)
    elif kind == "repeat":
        _number(step.get("times"), 1, 100, where, "times", integer=True)
        _validate_steps(step.get("steps"), where + ".steps", in_repeat=True)
    elif kind == "sleep":
        _number(step.get("seconds"), 0, 3600, where, "seconds")


def _validate_flow(step: dict, where: str) -> None:
    if step.get("flow") not in FLOWS:
        raise ConfigError(f"{where}.flow 无效")
    options = step.get("options", {})
    if not isinstance(options, dict):
        raise ConfigError(f"{where}.options 必须是对象")
    if step["flow"] == "quick_battle" and options.get("stage", "使魔的爱") not in ("使魔的爱", "虚轴之庭"):
        raise ConfigError(f"{where}.options.stage 无效")
    if step["flow"] not in ("stamina_farm", "bonus_double_stamina"):
        return
    at = where + ".options"
    _number(options.get("load_wait", LOAD_WAIT), 0, 3600, at, "load_wait")
    _number(options.get("max_runs", 20), 0 if step["flow"] == "stamina_farm" else 1, 30, at, "max_runs", integer=True)
    if options.get("first_clear", "auto") not in (True, False, "auto"):
        raise ConfigError(f"{at}.first_clear 必须是 auto 或布尔值")
    combat = options.get("combat", {})
    if not isinstance(combat, dict):
        raise ConfigError(f"{at}.combat 必须是对象")
    if {"skills", "shoot"} & combat.keys():
        # 旧格式的战斗按键不做迁移：悄悄忽略会让武器不再开火。
        raise ConfigError(f"{at}.combat 只支持 weapons（A/B/C 按键），不支持旧的 skills/shoot 写法")
    if combat.get("mode", "move_shoot") not in COMBAT_MODES:
        raise ConfigError(f"{at}.combat.mode 必须是 move_shoot 或 buttons")
    for name, default, low, high in (("max_cycles", 24, 1, 120), ("movement_ms", 6500, 100, 20000),
                                     ("hold_ms", 900, 100, 20000)):
        _number(combat.get(name, default), low, high, at + ".combat", name, integer=True)
    weapons = combat.get("weapons", {})
    if not isinstance(weapons, dict) or set(weapons) - set(WEAPON_SLOTS):
        raise ConfigError(f"{at}.combat.weapons 只能包含装备槽 A/B/C")
    for slot, control in weapons.items():
        at_slot = f"{at}.combat.weapons.{slot}"
        if not isinstance(control, dict):
            raise ConfigError(f"{at_slot} 必须是对象")
        if control.get("mode", "off") not in WEAPON_MODES:
            raise ConfigError(f"{at_slot}.mode 必须是 off、tap、hold 或 once")
        _number(control.get("x"), 0, 1600, at_slot, "x", integer=True)
        _number(control.get("y"), 0, 900, at_slot, "y", integer=True)


# ---- 日期规则 ----

def schedule_matches(schedule: dict, today: date) -> bool:
    kind = schedule["type"]
    if kind == "daily":
        return True
    if kind == "weekdays":
        return today.weekday() in schedule["days"]
    if kind == "dates":
        return today.isoformat() in schedule["dates"] or today.strftime("%m-%d") in schedule["dates"]
    return date.fromisoformat(schedule["start"]) <= today <= date.fromisoformat(schedule["end"])


def execution_day(runtime: dict, now: datetime) -> date:
    """任务日：刷新时间之前仍算前一天。"""
    reset = runtime.get("daily_reset_at", "00:00")
    return (now - timedelta(days=1)).date() if now.strftime("%H:%M") < reset else now.date()
