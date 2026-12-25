import copy

from .schema import DEFAULT_LAUNCH_STEPS, WEAPON_SLOTS


def _weapons():
    return {
        slot: {"x": x, "y": y, "mode": "tap" if slot == "C" else "off"}
        for slot, (x, y) in WEAPON_SLOTS.items()
    }


def _bonus_combat():
    return {
        "mode": "move_shoot",
        "hold_ms": 900,
        "movement_ms": 6500,
        "max_cycles": 24,
        "weapons": _weapons(),
    }


def _flow(flow, **options):
    return {
        "type": "game_flow",
        "flow": flow,
        **({"options": options} if options else {}),
    }


# This list matches the old default_config() result. The existing user config
# is loaded separately and may contain task instances added after installation.
PRESETS = [
    {
        "id": "launch",
        "name": "启动崩坏2",
        "kind": "daily",
        "enabled": True,
        "schedule": {"type": "daily"},
        "steps": DEFAULT_LAUNCH_STEPS,
        "required": True,
        "frequency": "every_run",
    },
    {
        "id": "signin",
        "name": "签到、连登与生日奖励",
        "kind": "daily",
        "enabled": True,
        "schedule": {"type": "daily"},
        "steps": [_flow("claim_login_rewards")],
        "frequency": "every_run",
    },
    {
        "id": "dismiss_popups",
        "name": "关闭登录弹窗",
        "kind": "daily",
        "enabled": False,
        "schedule": {"type": "daily"},
        "steps": [_flow("dismiss_login_popups")],
        "frequency": "every_run",
    },
    {
        "id": "mail",
        "name": "领取邮件",
        "kind": "daily",
        "enabled": False,
        "schedule": {"type": "daily"},
        "steps": [_flow("claim_mail")],
        "frequency": "once_per_day",
    },
    {
        "id": "guild_daily",
        "name": "领取社团每日奖励",
        "kind": "daily",
        "enabled": True,
        "schedule": {"type": "daily"},
        "steps": [_flow("claim_guild_daily")],
        "frequency": "once_per_day",
    },
    {
        "id": "resonance_refresh",
        "name": "崩坏屋共鸣屋免费刷新",
        "kind": "daily",
        "enabled": True,
        "schedule": {"type": "daily"},
        "steps": [_flow("refresh_resonance")],
        "frequency": "once_per_day",
    },
    {
        "id": "free_gift",
        "name": "领取零时馈礼",
        "kind": "daily",
        "enabled": True,
        "schedule": {"type": "daily"},
        "steps": [_flow("free_gift")],
        "frequency": "once_per_day",
    },
    {
        "id": "familiar_love",
        "name": "使魔的爱快捷战斗",
        "kind": "daily",
        "enabled": True,
        "schedule": {"type": "daily"},
        "steps": [_flow("quick_battle", stage="使魔的爱")],
        "frequency": "once_per_day",
    },
    {
        "id": "axis_garden",
        "name": "虚轴之庭快捷战斗",
        "kind": "daily",
        "enabled": True,
        "schedule": {"type": "daily"},
        "steps": [_flow("quick_battle", stage="虚轴之庭")],
        "frequency": "once_per_day",
    },
    {
        "id": "expeditions",
        "name": "使魔探险领取与派遣",
        "kind": "daily",
        "enabled": True,
        "schedule": {"type": "daily"},
        "steps": [_flow("expeditions")],
        "frequency": "every_run",
    },
    {
        "id": "stamina_farm",
        "name": "日常体力本刷 BONUS",
        "kind": "daily",
        "enabled": True,
        "schedule": {"type": "daily"},
        "steps": [_flow("stamina_farm", first_clear="auto", max_runs=20, combat=_bonus_combat())],
        "frequency": "once_per_day",
    },
    {
        "id": "bonus_double_stamina",
        "name": "双倍体力额外 BONUS",
        "kind": "daily",
        "enabled": True,
        "schedule": {"type": "daily"},
        "steps": [_flow("bonus_double_stamina", combat={"weapons": _weapons()})],
        "frequency": "once_per_day",
    },
    {
        "id": "presence",
        "name": "领取存在感奖励",
        "kind": "daily",
        "enabled": True,
        "schedule": {"type": "daily"},
        "steps": [_flow("claim_presence")],
        "frequency": "every_run",
    },
    {
        "id": "weekly_rewards",
        "name": "领取每周奖励",
        "kind": "daily",
        "enabled": True,
        "schedule": {"type": "daily"},
        "steps": [_flow("claim_weekly")],
        "frequency": "once_per_day",
    },
    {
        "id": "stamina_farm_after_presence",
        "name": "领取奖励后刷 BONUS",
        "kind": "daily",
        "enabled": True,
        "schedule": {"type": "daily"},
        "steps": [_flow("stamina_farm", first_clear=False, max_runs=0, combat=_bonus_combat())],
        "frequency": "every_run",
    },
    {
        "id": "daily_rewards",
        "name": "BONUS 后再次领取存在感奖励",
        "kind": "daily",
        "enabled": True,
        "schedule": {"type": "daily"},
        "steps": [_flow("claim_presence")],
        "frequency": "once_per_day",
    },
    {
        "id": "festival_event",
        "name": "节日活动奖励",
        "kind": "event",
        "enabled": False,
        "schedule": {"type": "range", "start": "2099-01-01", "end": "2099-01-07"},
        "steps": [
            {"type": "wait_image", "image": "home.png", "timeout": 30},
            {
                "type": "tap_image",
                "image": "event_entry.png",
                "on_missing": "skip_task",
                "timeout": 3,
            },
            {
                "type": "repeat",
                "times": 10,
                "steps": [
                    {
                        "type": "tap_image",
                        "image": "event_claim.png",
                        "timeout": 2,
                        "on_missing": "break_repeat",
                        "wait": 1,
                    }
                ],
            },
            {"type": "key", "code": 4},
        ],
        "frequency": "once_per_day",
    },
]


def task_presets():
    tasks = copy.deepcopy(PRESETS)
    for task in tasks:
        task["enabled"] = task["id"] != "festival_event"
    return tasks


def default_config():
    return {
        "version": 1,
        "emulator": {
            "adb_path": "builtin",
            "serial": "auto",
            "executable": "",
            "arguments": [],
            "launch_delay": 10,
            "stop_after_run": False,
            "package": "com.miHoYo.HSoDv2BiliBiliRelease",
        },
        "runtime": {
            "template_dir": "templates",
            "run_dir": "logs",
            "image_timeout": 12,
            "stop_on_error": False,
            "close_tool_after_run": False,
            "ocr_legacy_upscale": False,
            "daily_reset_at": "04:00",
        },
        "tasks": copy.deepcopy(PRESETS),
    }
