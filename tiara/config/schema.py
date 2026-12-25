import re


ID_PATTERN = re.compile(r"^[a-zA-Z][a-zA-Z0-9_-]*$")
CLOCK_PATTERN = r"(?:[01]\d|2[0-3]):[0-5]\d"

STEP_TYPES = (
    "launch_game",
    "wait_image",
    "tap_image",
    "tap",
    "swipe",
    "key",
    "sleep",
    "screenshot",
    "repeat",
    "if_image",
    "game_flow",
)
FLOWS = (
    "enter_game",
    "dismiss_login_popups",
    "claim_login_rewards",
    "claim_mail",
    "claim_guild_daily",
    "refresh_resonance",
    "free_gift",
    "quick_battle",
    "stamina_farm",
    "expeditions",
    "claim_presence",
    "claim_weekly",
    "bonus_double_stamina",
)
KINDS = ("daily", "event", "birthday", "custom")
FREQUENCIES = ("every_run", "once_per_day")
ON_MISSING = ("fail", "continue", "skip_task", "break_repeat")
COMBAT_MODES = ("move_shoot", "buttons")
WEAPON_MODES = ("off", "tap", "hold", "once")
WEAPON_SLOTS = {"A": (1255, 790), "B": (1480, 790), "C": (1480, 565)}
EMULATOR_FIELDS = (
    "adb_path",
    "serial",
    "executable",
    "arguments",
    "launch_delay",
    "stop_after_run",
    "package",
)
RUNTIME_FIELDS = (
    "template_dir",
    "run_dir",
    "image_timeout",
    "stop_on_error",
    "close_tool_after_run",
    "ocr_legacy_upscale",
    "daily_reset_at",
)
LAUNCH_WAIT = 5
LOAD_WAIT = 4
LEGACY_LAUNCH_STEPS = [
    {"type": "launch_game", "wait": 20},
    {"type": "game_flow", "flow": "enter_game"},
]
DEFAULT_LAUNCH_STEPS = [
    {"type": "launch_game", "wait": LAUNCH_WAIT},
    {"type": "game_flow", "flow": "enter_game"},
]
