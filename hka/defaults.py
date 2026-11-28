# enter_game polls for the home screen; the fixed wait only covers the moment
# before the first readable frame.
LAUNCH_WAIT = 5
DEFAULT_LAUNCH_STEPS = [{"type": "launch_game", "wait": LAUNCH_WAIT}, {"type": "game_flow", "flow": "enter_game"}]
# The stock wait until 2026.11.28. Stock steps in existing files match it and migrate.
LEGACY_LAUNCH_STEPS = [{"type": "launch_game", "wait": 20}, {"type": "game_flow", "flow": "enter_game"}]
# _combat already waits for the battle HUD; this only precedes that wait.
LOAD_WAIT = 4

LEGACY_POPUP_STEPS = [
    {"type": "repeat", "times": 6, "steps": [
        {"type": "tap_image", "image": "popup_close.png", "region": [0.65, 0.08, 0.95, 0.5],
         "timeout": 2, "on_missing": "break_repeat", "wait": 0.7}]},
    {"type": "tap_image", "image": "announcement_close.png", "region": [0.8, 0, 1, 0.25],
     "timeout": 3, "on_missing": "continue", "wait": 0.7},
]

DEFAULT_CONFIG = {
    "version": 1,
    "emulator": {
        "adb_path": "builtin",
        "serial": "auto",
        "executable": "",
        "arguments": [],
        "launch_delay": 10,
        "stop_after_run": False,
        "package": "com.miHoYo.HSoDv2Original",
    },
    "runtime": {"template_dir": "templates", "run_dir": "logs", "image_timeout": 12, "stop_on_error": False,
                "close_tool_after_run": False, "ocr_legacy_upscale": False},
    "tasks": [
        {"id": "launch", "frequency": "every_run", "name": "启动崩坏2", "kind": "daily", "enabled": True, "schedule": {"type": "daily"},
         "steps": DEFAULT_LAUNCH_STEPS, "required": True},
        {"id": "signin", "frequency": "every_run", "name": "签到、连登与生日奖励", "kind": "daily", "enabled": True, "schedule": {"type": "daily"},
         "steps": [{"type": "game_flow", "flow": "claim_login_rewards"}]},
        {"id": "dismiss_popups", "frequency": "every_run", "name": "关闭登录弹窗", "kind": "daily", "enabled": False, "schedule": {"type": "daily"},
         "steps": [{"type": "game_flow", "flow": "dismiss_login_popups"}]},
        {"id": "mail", "frequency": "once_per_day", "name": "领取邮件", "kind": "daily", "enabled": False, "schedule": {"type": "daily"},
         "steps": [{"type": "game_flow", "flow": "claim_mail"}]},
        {"id": "guild_daily", "frequency": "once_per_day", "name": "领取社团每日奖励", "kind": "daily", "enabled": True,
         "schedule": {"type": "daily"}, "steps": [{"type": "game_flow", "flow": "claim_guild_daily"}]},
        {"id": "resonance_refresh", "frequency": "once_per_day", "name": "崩坏屋共鸣屋免费刷新", "kind": "daily", "enabled": False,
         "schedule": {"type": "daily"}, "steps": [{"type": "game_flow", "flow": "refresh_resonance"}]},
        {"id": "free_gift", "frequency": "once_per_day", "name": "领取零时馈礼", "kind": "daily", "enabled": False,
         "schedule": {"type": "daily"}, "steps": [{"type": "game_flow", "flow": "free_gift"}]},
        {"id": "familiar_love", "frequency": "once_per_day", "name": "使魔的爱快捷战斗", "kind": "daily", "enabled": False,
         "schedule": {"type": "daily"}, "steps": [{"type": "game_flow", "flow": "quick_battle", "options": {"stage": "使魔的爱"}}]},
        {"id": "axis_garden", "frequency": "once_per_day", "name": "虚轴之庭快捷战斗", "kind": "daily", "enabled": False,
         "schedule": {"type": "daily"}, "steps": [{"type": "game_flow", "flow": "quick_battle", "options": {"stage": "虚轴之庭"}}]},
        {"id": "expeditions", "frequency": "every_run", "name": "使魔探险领取与派遣", "kind": "daily", "enabled": False,
         "schedule": {"type": "daily"}, "steps": [{"type": "game_flow", "flow": "expeditions"}]},
        {"id": "stamina_farm", "frequency": "once_per_day", "name": "日常体力本刷 BONUS", "kind": "daily", "enabled": False,
         "schedule": {"type": "daily"}, "steps": [{"type": "game_flow", "flow": "stamina_farm", "options": {
             "first_clear": "auto", "max_runs": 20,
             "combat": {"mode": "move_shoot", "hold_ms": 900, "movement_ms": 6500, "max_cycles": 24,
                        "weapons": {"A": {"x": 1255, "y": 790, "mode": "off"},
                                    "B": {"x": 1480, "y": 790, "mode": "off"},
                                    "C": {"x": 1480, "y": 565, "mode": "tap"}}}}}]},
        {"id": "bonus_double_stamina", "frequency": "once_per_day", "name": "双倍体力额外 BONUS", "kind": "daily", "enabled": False,
         "schedule": {"type": "daily"}, "steps": [{"type": "game_flow", "flow": "bonus_double_stamina"}]},
        {"id": "presence", "frequency": "every_run", "name": "领取存在感奖励", "kind": "daily", "enabled": False,
         "schedule": {"type": "daily"}, "steps": [{"type": "game_flow", "flow": "claim_presence"}]},
        {"id": "weekly_rewards", "frequency": "once_per_day", "name": "领取每周奖励", "kind": "daily", "enabled": False,
         "schedule": {"type": "daily"}, "steps": [{"type": "game_flow", "flow": "claim_weekly"}]},
        {"id": "stamina_farm_after_presence", "frequency": "every_run", "name": "领取奖励后刷 BONUS", "kind": "daily", "enabled": False,
         "schedule": {"type": "daily"}, "steps": [{"type": "game_flow", "flow": "stamina_farm", "options": {
             "first_clear": False, "max_runs": 0,
             "combat": {"mode": "move_shoot", "hold_ms": 900, "movement_ms": 6500, "max_cycles": 24,
                        "weapons": {"A": {"x": 1255, "y": 790, "mode": "off"},
                                    "B": {"x": 1480, "y": 790, "mode": "off"},
                                    "C": {"x": 1480, "y": 565, "mode": "tap"}}}}}]},
        {"id": "daily_rewards", "frequency": "once_per_day", "name": "BONUS 后再次领取存在感奖励", "kind": "daily", "enabled": False,
         "schedule": {"type": "daily"}, "steps": [{"type": "game_flow", "flow": "claim_presence"}]},
        {"id": "festival_event", "frequency": "once_per_day", "name": "节日活动奖励", "kind": "event", "enabled": False,
         "schedule": {"type": "range", "start": "2099-01-01", "end": "2099-01-07"},
         "steps": [{"type": "wait_image", "image": "home.png", "timeout": 30},
                   {"type": "tap_image", "image": "event_entry.png", "on_missing": "skip_task", "timeout": 3},
                   {"type": "repeat", "times": 10, "steps": [{"type": "tap_image", "image": "event_claim.png", "timeout": 2, "on_missing": "break_repeat", "wait": 1}]},
                   {"type": "key", "code": 4}]},
    ],
}
