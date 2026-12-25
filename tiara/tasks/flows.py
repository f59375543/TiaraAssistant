"""Bind the v1 flow names to their task domains."""
from .battle import Battle
from .expeditions import Expeditions
from .rewards import Rewards


HANDLERS = {
    "enter_game": Rewards,
    "claim_login_rewards": Rewards,
    "dismiss_login_popups": Rewards,
    "claim_mail": Rewards,
    "claim_guild_daily": Rewards,
    "refresh_resonance": Rewards,
    "free_gift": Rewards,
    "quick_battle": Battle,
    "expeditions": Expeditions,
    "stamina_farm": Battle,
    "bonus_double_stamina": Battle,
    "claim_presence": Rewards,
    "claim_weekly": Rewards,
}


def run_flow(runner, step):
    name = step["flow"]
    if name not in HANDLERS:
        raise ValueError(f"未知游戏流程: {name}")
    domain = HANDLERS[name](runner)
    return getattr(domain, name)(step.get("options", {}))
