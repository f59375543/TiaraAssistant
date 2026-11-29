"""界面文案，以及步骤、流程名称和“添加步骤”的纯逻辑。界面和测试共用，不依赖 tkinter。"""
from __future__ import annotations

import json
import time

TITLE = "蒂亚拉小助手 NEXT"
PLAN_LABELS = {"pending": "待执行", "completed": "已完成", "attempted": "已尝试未完成", "disabled": "未启用",
               "outside_schedule": "日期未到", "not_selected": "未选择", "stopped_after_error": "前序失败",
               "not_started": "未开始", "cancelled": "已取消"}
RUN_LABELS = {"success": "已完成", "failed": "运行失败", "cancelled": "已取消", "partial": "部分完成",
              "nothing_to_do": "无待执行任务"}
TASK_LABELS = {"success": "完成", "skipped": "跳过", "failed": "失败", "cancelled": "取消"}
FLOW_NAMES = {"enter_game": "进入上次服务器", "dismiss_login_popups": "关闭登录弹窗",
              "claim_login_rewards": "签到、连登与生日奖励", "claim_mail": "领取邮件附件",
              "claim_guild_daily": "领取社团每日奖励", "refresh_resonance": "共鸣屋免费刷新", "free_gift": "零时馈礼",
              "quick_battle": "快捷战斗", "stamina_farm": "体力本刷取", "expeditions": "使魔探险",
              "claim_presence": "存在感奖励", "claim_weekly": "每周奖励", "bonus_double_stamina": "双倍体力额外 BONUS"}
STEP_TYPES = {"game_flow": "游戏流程", "tap_image": "点击图像", "wait_image": "等待图像", "tap": "点击坐标",
              "sleep": "等待秒数", "key": "返回键", "launch_game": "启动游戏", "screenshot": "保存截图",
              "repeat": "重复领取", "if_image": "图像条件", "swipe": "滑动"}
# “添加步骤”里可选的类型和顺序，与原程序一致；滑动只能通过步骤 JSON 使用。
ADD_STEP_TYPES = tuple(text for kind, text in STEP_TYPES.items() if kind != "swipe")
# 添加步骤时可选的流程：先是登录后的几个领取流程，其余按执行顺序排列。
ADD_FLOWS = (("enter_game", None), ("claim_login_rewards", None), ("claim_mail", None), ("claim_guild_daily", None),
             ("dismiss_login_popups", None), ("refresh_resonance", None), ("free_gift", None),
             ("quick_battle", "使魔的爱"), ("quick_battle", "虚轴之庭"), ("stamina_farm", None), ("expeditions", None),
             ("claim_presence", None), ("claim_weekly", None), ("bonus_double_stamina", None))
KIND_LABELS = {"daily": "日常", "event": "节日活动", "birthday": "角色生日", "custom": "自定义"}
FREQUENCY_LABELS = {"once_per_day": "每天只执行一次", "every_run": "每次运行都执行"}
COMBAT_MODES = {"move_shoot": "移动并执行 A/B/C", "buttons": "原地执行 A/B/C（自动套）"}
WEAPON_MODES = {"off": "关闭", "tap": "循环点按", "hold": "循环长按", "once": "仅进图一次"}
SLOT_NAMES = {"A": "左下", "B": "右下", "C": "右上"}
BONUS_FLOWS = ("stamina_farm", "bonus_double_stamina")


def key_of(mapping: dict, label: str, default):
    """由界面文字反查键；下拉框里没有这个值时用默认值。"""
    return next((key for key, value in mapping.items() if value == label), default)


def step_label(step: dict) -> str:
    """步骤在列表里显示的一行说明。"""
    kind = step.get("type")
    name = STEP_TYPES.get(kind, kind)
    if kind == "game_flow":
        detail = FLOW_NAMES.get(step.get("flow"), step.get("flow"))
        stage = step.get("options", {}).get("stage")
        return f"{name} · {detail}" + (f" · {stage}" if stage else "")
    if "image" in step:
        detail = str(step["image"])
    elif "name" in step:
        detail = str(step["name"])
    elif "x" in step:
        detail = f"{step['x']},{step['y']}"
    elif "seconds" in step:
        detail = f"{step['seconds']} 秒"
    elif "times" in step:
        detail = f"{step['times']} 次"
    else:
        detail = ""
    return f"{name} · {detail}" if detail else name


def new_step(kind: str, value: str) -> dict:
    """按“添加步骤”里选的类型和填的内容生成一个步骤。"""
    value = value.strip()
    if kind == "game_flow":
        if not value:
            raise ValueError("请选择游戏流程")
        flow, _, stage = value.partition(":")
        step = {"type": kind, "flow": flow}
        if stage:
            step["options"] = {"stage": stage}
        return step
    if kind in ("tap_image", "wait_image", "if_image", "repeat") and not value:
        raise ValueError("请填写流程或模板名")
    if kind == "tap_image":
        return {"type": kind, "image": value, "timeout": 8, "wait": 1}
    if kind == "wait_image":
        return {"type": kind, "image": value, "timeout": 20}
    if kind == "if_image":
        return {"type": kind, "image": value, "then": [], "else": []}
    if kind == "repeat":
        return {"type": kind, "times": 10,
                "steps": [{"type": "tap_image", "image": value, "timeout": 2, "on_missing": "break_repeat", "wait": 1}]}
    if kind == "tap":
        try:
            x, y = (float(part) for part in value.split(","))
        except ValueError:
            raise ValueError("坐标请输入 0 到 1 之间的 x,y") from None
        if 0 <= x <= 1 and 0 <= y <= 1:
            return {"type": kind, "x": x, "y": y}
        raise ValueError("坐标请输入 0 到 1 之间的 x,y")
    if kind == "sleep":
        try:
            seconds = float(value)
        except ValueError:
            raise ValueError("请输入 0 到 3600 秒") from None
        if 0 <= seconds <= 3600:
            return {"type": kind, "seconds": seconds}
        raise ValueError("请输入 0 到 3600 秒")
    if kind == "key":
        return {"type": kind, "code": 4}
    if kind == "launch_game":
        return {"type": kind, "wait": 20}
    return {"type": "screenshot", "name": "manual"}


def flow_choice(label: str) -> tuple[str, str | None]:
    """“添加步骤”里选中的流程文字 → (流程 ID, 关卡)；关卡只有快捷战斗才有。"""
    for flow, stage in ADD_FLOWS:
        if FLOW_NAMES[flow] + (f":{stage}" if stage else "") == label:
            return flow, stage
    raise ValueError("请选择游戏流程")


def preset_insert_index(tasks: list[dict], task_id: str, order: list[str]) -> int:
    """内置任务按预设顺序插入：放在第一个排在它后面的任务之前，没有就放在末尾。"""
    rank = order.index(task_id)
    return next((index for index, task in enumerate(tasks)
                 if task["id"] in order and order.index(task["id"]) > rank), len(tasks))


def custom_task_id(tasks: list[dict]) -> str:
    task_id = "custom_" + format(int(time.time() * 1000), "x")
    while any(task["id"] == task_id for task in tasks):
        task_id += "_1"
    return task_id


def dumps(value) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2)


def result_outcome(result: dict | None) -> str:
    return RUN_LABELS.get(result.get("status"), "运行结束") if result else "暂无记录"


def result_summary(result: dict | None) -> str:
    """“上次运行”后面的说明：时间、各类数量和连接错误。"""
    if not result:
        return "完成一次运行后，可在这里查看结果。"
    finished = (result.get("finished_at") or result.get("started_at") or "").replace("T", " ")
    counts = [f"{label} {total} 项" for status, label in (("success", "完成"), ("skipped", "跳过"),
                                                         ("failed", "失败"), ("cancelled", "取消"))
              if (total := sum(task.get("status") == status for task in result.get("tasks", [])))]
    if len(result.get("not_run", [])):
        counts.append(f"未执行 {len(result['not_run'])} 项")
    summary = " · ".join(part for part in (result.get("setup_error"), " · ".join(counts)) if part)
    return " ｜ ".join(part for part in (finished, summary) if part)


def attention_text(result: dict | None) -> str:
    """“需要处理”的提示文字。报告里这一项不是对象时当作没有：坏文件不该让界面打不开。"""
    attention = (result or {}).get("attention_required")
    message = attention.get("message") if isinstance(attention, dict) else None
    return "需要处理：" + message if isinstance(message, str) and message else ""
