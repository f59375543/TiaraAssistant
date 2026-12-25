import copy
import json
import re
from datetime import date
from pathlib import Path

from tiara.core.clock import execution_day

from .schema import (
    CLOCK_PATTERN,
    COMBAT_MODES,
    FLOWS,
    FREQUENCIES,
    ID_PATTERN,
    KINDS,
    LAUNCH_WAIT,
    LEGACY_LAUNCH_STEPS,
    LOAD_WAIT,
    ON_MISSING,
    STEP_TYPES,
    WEAPON_MODES,
    WEAPON_SLOTS,
    DEFAULT_LAUNCH_STEPS,
)


class ConfigError(ValueError):
    pass


def load_config(path):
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


def normalize(data):
    emulator = {
        key: data.get("emulator", {}).get(key, default)
        for key, default in (
            ("adb_path", "builtin"),
            ("serial", "auto"),
            ("executable", ""),
            ("arguments", []),
            ("launch_delay", 10),
            ("stop_after_run", False),
            ("package", ""),
        )
    }
    runtime = {
        key: data.get("runtime", {}).get(key, default)
        for key, default in (
            ("template_dir", "templates"),
            ("run_dir", "logs"),
            ("image_timeout", 12),
            ("stop_on_error", False),
            ("close_tool_after_run", False),
            ("ocr_legacy_upscale", False),
            ("daily_reset_at", "00:00"),
        )
    }
    tasks = []
    for task in data["tasks"]:
        if isinstance(task, dict) and task.get("id") == "launch" and task.get("steps") in (
            DEFAULT_LAUNCH_STEPS,
            LEGACY_LAUNCH_STEPS,
        ):
            task = dict(task, required=task.get("required", True))
            if task["steps"] == LEGACY_LAUNCH_STEPS:
                task["steps"] = copy.deepcopy(DEFAULT_LAUNCH_STEPS)
        tasks.append(task)
    return {"version": 1, "emulator": emulator, "runtime": runtime, "tasks": tasks}


def save_config(path, data):
    data = normalize(copy.deepcopy(data))
    validate(data)
    path = Path(path).resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    temporary.replace(path)


def _number(value, low, high, where, name, integer=False):
    types = (int,) if integer else (int, float)
    if type(value) not in types or not low <= value <= high:
        unit = "整数" if integer else "数值"
        raise ConfigError(f"{where}.{name} 必须是 {low} 到 {high} 之间的{unit}")


def _text(value, where, name):
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{where}.{name} 必须是非空字符串")


def _clock(value, where, name):
    if not isinstance(value, str) or not re.fullmatch(CLOCK_PATTERN, value):
        raise ConfigError(f"{where}.{name} 必须是 HH:MM")


def validate(data):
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
    if not isinstance(arguments, list) or not all(isinstance(value, str) for value in arguments):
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
    ids = {}
    for index, task in enumerate(tasks):
        where = f"tasks[{index}]"
        if not isinstance(task, dict):
            raise ConfigError(f"{where} 必须是对象")
        task_id = task.get("id")
        if not isinstance(task_id, str) or not ID_PATTERN.fullmatch(task_id):
            raise ConfigError(f"{where}.id 只能包含英文字母、数字、_、-，且以字母开头")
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


def _validate_schedule(schedule, where):
    if not isinstance(schedule, dict) or schedule.get("type") not in (
        "daily",
        "weekdays",
        "dates",
        "range",
    ):
        raise ConfigError(f"{where}.type 必须是 daily、weekdays、dates 或 range")
    kind = schedule["type"]
    if kind == "weekdays":
        days = schedule.get("days")
        if not isinstance(days, list) or not days or any(
            type(day) is not int or not 0 <= day <= 6 for day in days
        ):
            raise ConfigError(f"{where}.days 必须是 0-6 的数组，周一为 0")
    if kind == "dates":
        dates = schedule.get("dates")
        if not isinstance(dates, list) or not dates or not all(_valid_date(value) for value in dates):
            raise ConfigError(f"{where}.dates 必须是 YYYY-MM-DD 或 MM-DD 数组")
    if kind == "range":
        try:
            start = date.fromisoformat(schedule["start"])
            end = date.fromisoformat(schedule["end"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ConfigError(f"{where} 范围日期格式应为 YYYY-MM-DD") from exc
        if start > end:
            raise ConfigError(f"{where}.start 不能晚于 end")


def _valid_date(value):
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


def _validate_steps(steps, where, in_repeat=False):
    if not isinstance(steps, list):
        raise ConfigError(f"{where} 必须是数组")
    for index, step in enumerate(steps):
        if not isinstance(step, dict) or step.get("type") not in STEP_TYPES:
            raise ConfigError(f"{where}[{index}].type 无效")
        _validate_step(step, f"{where}[{index}]", in_repeat)


def _validate_step(step, where, in_repeat):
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
        if (
            not isinstance(region, list)
            or len(region) != 4
            or any(type(value) not in (int, float) or not 0 <= value <= 1 for value in region)
            or region[0] >= region[2]
            or region[1] >= region[3]
        ):
            raise ConfigError(f"{where}.region 必须是 [左, 上, 右, 下] 的比例坐标")
        if step.get("on_missing", "fail") not in ON_MISSING:
            raise ConfigError(f"{where}.on_missing 必须是 fail、continue、skip_task 或 break_repeat")
        if step.get("on_missing") == "break_repeat" and (not in_repeat or kind == "if_image"):
            raise ConfigError(f"{where}.on_missing 的 break_repeat 只适用于循环内的等待或点击图像步骤")
        if kind == "if_image":
            _validate_steps(step.get("then", []), where + ".then", in_repeat=in_repeat)
            _validate_steps(step.get("else", []), where + ".else", in_repeat=in_repeat)
    elif kind in ("tap", "swipe"):
        fields = ("x", "y") if kind == "tap" else ("x1", "y1", "x2", "y2")
        for field in fields:
            _number(step.get(field), 0, 1, where, field)
        if kind == "swipe":
            _number(step.get("duration_ms", 400), 0, 3600000, where, "duration_ms", integer=True)
    elif kind == "repeat":
        _number(step.get("times"), 1, 100, where, "times", integer=True)
        _validate_steps(step.get("steps"), where + ".steps", in_repeat=True)
    elif kind == "sleep":
        _number(step.get("seconds"), 0, 3600, where, "seconds")


def _validate_flow(step, where):
    if step.get("flow") not in FLOWS:
        raise ConfigError(f"{where}.flow 无效")
    options = step.get("options", {})
    if not isinstance(options, dict):
        raise ConfigError(f"{where}.options 必须是对象")
    if step["flow"] == "quick_battle" and options.get("stage", "使魔的爱") not in (
        "使魔的爱",
        "虚轴之庭",
    ):
        raise ConfigError(f"{where}.options.stage 无效")
    if step["flow"] not in ("stamina_farm", "bonus_double_stamina"):
        return
    at = where + ".options"
    _number(options.get("load_wait", LOAD_WAIT), 0, 3600, at, "load_wait")
    _number(
        options.get("max_runs", 20),
        0 if step["flow"] == "stamina_farm" else 1,
        30,
        at,
        "max_runs",
        integer=True,
    )
    if options.get("first_clear", "auto") not in (True, False, "auto"):
        raise ConfigError(f"{at}.first_clear 必须是 auto 或布尔值")
    combat = options.get("combat", {})
    if not isinstance(combat, dict):
        raise ConfigError(f"{at}.combat 必须是对象")
    if {"skills", "shoot"} & combat.keys():
        raise ConfigError(f"{at}.combat 只支持 weapons（A/B/C 按键），不支持旧的 skills/shoot 写法")
    if combat.get("mode", "move_shoot") not in COMBAT_MODES:
        raise ConfigError(f"{at}.combat.mode 必须是 move_shoot 或 buttons")
    for name, default, low, high in (
        ("max_cycles", 24, 1, 120),
        ("movement_ms", 6500, 100, 20000),
        ("hold_ms", 900, 100, 20000),
    ):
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


def schedule_matches(schedule, today):
    kind = schedule["type"]
    if kind == "daily":
        return True
    if kind == "weekdays":
        return today.weekday() in schedule["days"]
    if kind == "dates":
        return today.isoformat() in schedule["dates"] or today.strftime("%m-%d") in schedule["dates"]
    return date.fromisoformat(schedule["start"]) <= today <= date.fromisoformat(schedule["end"])
