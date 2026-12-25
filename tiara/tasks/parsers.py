import re
from dataclasses import dataclass

from tiara.config import WEAPON_SLOTS
from tiara.core.errors import EquipmentFull, SkipTask
from tiara.ocr import Hit


class StaminaTooLow(SkipTask):
    def __init__(self, balance):
        self.balance = balance
        super().__init__(f"普通体力 {balance} 不足 50，已停止 BONUS 刷取")


def center(hit):
    return hit.x + hit.width // 2, hit.y + hit.height // 2


def weapon_plan(combat):
    plan = combat.get("weapons", {"C": {"mode": "tap"}})
    return {
        slot: {"x": x, "y": y, "mode": "off", **plan.get(slot, {})}
        for slot, (x, y) in WEAPON_SLOTS.items()
    }


def check_equipment(hits):
    words = "".join(
        re.sub(r"\s+", "", hit.text)
        for hit in hits
        if 180 <= hit.x <= 1400 and 130 <= hit.y <= 800
    )
    if "装备" not in words:
        return
    if any(text in words for text in ("装备已满", "装备已经满", "装备已达到上限")):
        raise EquipmentFull()
    if any(text in words for text in ("未满", "未达到上限", "未达上限")):
        return
    inventory = any(
        text in words
        for text in ("仓库", "背包", "装备数量", "持有装备", "装备栏", "装备空间")
    )
    full = any(
        text in words
        for text in ("已满", "已达上限", "达到上限", "超过上限", "空间不足", "容量不足", "格子不足")
    )
    if inventory and full:
        raise EquipmentFull()


@dataclass(frozen=True)
class Card:
    name: str
    state: str
    duration: int | None = None
    remaining: int | None = None
    button: Hit | None = None


def _seconds(label, hits):
    times = []
    for hit in hits:
        match = re.fullmatch(
            label + r":?(\d{1,2}):([0-5]\d):([0-5]\d)",
            re.sub(r"\s+", "", hit.text).replace("：", ":"),
        )
        if match:
            hours, minutes, seconds = map(int, match.groups())
            times.append(3600 * hours + 60 * minutes + seconds)
    return times[0] if len(times) == 1 else None


def parse_cards(hits):
    titles = [
        hit
        for hit in hits
        if 360 <= hit.x <= 585
        and hit.x + hit.width <= 790
        and 252 <= hit.y
        and hit.y + hit.height <= 872
        and re.search(r"[\u3400-\u9fff]", hit.text)
    ]
    cards = []
    for title in sorted(titles, key=lambda hit: hit.y):
        if any(other is not title and abs(other.y - title.y) < 45 for other in titles):
            continue
        name = re.sub(r"\s+", "", title.text)
        header = [hit for hit in hits if 1000 <= hit.x <= 1260 and abs(hit.y - title.y) <= 24]
        body = [
            hit
            for hit in hits
            if 80 <= hit.y - title.y <= 150 and hit.y + hit.height <= 872
        ]
        duration = _seconds("需要时间", header)
        remaining = _seconds("剩余时间", [hit for hit in body if 640 <= hit.x <= 890])
        buttons = [
            hit
            for hit in body
            if 1150 <= hit.x <= 1320 and hit.text.strip() == "点击选择使魔"
        ]
        if duration and len(buttons) == 1 and remaining is None:
            cards.append(Card(name, "selectable", duration=duration, button=buttons[0]))
        elif remaining is not None and duration is None and not buttons:
            cards.append(Card(name, "running", remaining=remaining))
        elif duration is None and not buttons and title.y + 150 + title.height > 872:
            cards.append(Card(name, "partial"))
        else:
            cards.append(Card(name, "unknown", duration=duration))
    return cards


def selected_card(cards, button):
    if button.text.strip() != "点击选择使魔":
        return None
    matches = [
        card
        for card in cards
        if card.button is not None
        and abs(card.button.x - button.x) <= 35
        and abs(card.button.y - button.y) <= 25
    ]
    if len(matches) != 1 or sum(card.name == matches[0].name for card in cards) != 1:
        return None
    return matches[0]


def freshly_running(cards, previous, elapsed):
    if previous.state != "selectable" or not previous.duration or elapsed < 0:
        return None
    matches = [card for card in cards if card.name == previous.name]
    if len(matches) != 1:
        return None
    current = matches[0]
    if (
        current.state == "running"
        and current.remaining is not None
        and 0 <= previous.duration - current.remaining <= elapsed + 3
    ):
        return current
    return None
