"""游戏流程。画面统一按 1600×900 横屏处理。

会消耗体力或货币的操作，提交前都在当前这一帧画面上重新核对；不认识的界面一律停下。
"""
from __future__ import annotations

import io
import re
import time
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageChops, ImageStat

from . import timings
from .adb import AdbError, AdbTransportError
from .config import FLOWS, LOAD_WAIT, WEAPON_SLOTS
from .ocr import (Hit, double_stamina, find_text, integer_after, map_page, read_stamina_hud, read_text,
                  stage_labels, stamina)
from .runner import EquipmentFull, NavigationError, SkipTask
from .vision import Frame, find_image

ASSETS = Path(__file__).resolve().parents[1] / "assets"
FULL = (0, 0, 1600, 900)
RECEIPT_BACKDROP = (1450, 740)
TASK_TABS = ("存在感", "每周任务", "使魔探险")
# 关卡地图的章节过场（地图变暗、正中只显示章节名，关卡图标要等它结束）：最多等这么久；
# 过了前一个时长还没结束，就点一次地图空白处。
TITLE_CARD_TAP_AFTER = 10.0
TITLE_CARD_WAIT = 40.0
TITLE_CARD_TAP_POINT = (150, 570)
STAGE_LABEL = re.compile(r"(?:\d+-\d+|BONUS)", re.I)


class StaminaTooLow(SkipTask):
    def __init__(self, balance: int):
        self.balance = balance
        super().__init__(f"普通体力 {balance} 不足 50，已停止 BONUS 刷取")


def center(hit: Hit) -> tuple[int, int]:
    return hit.x + hit.width // 2, hit.y + hit.height // 2


def weapon_plan(combat: dict) -> dict[str, dict]:
    """A/B/C 三个武器槽的按键设置。没有给出 weapons 时，沿用默认的右下武器循环点按。"""
    plan = combat.get("weapons", {"C": {"mode": "tap"}})
    return {slot: {"x": x, "y": y, "mode": "off", **plan.get(slot, {})} for slot, (x, y) in WEAPON_SLOTS.items()}


def check_equipment(hits: list[Hit]) -> None:
    """画面中央出现“装备已满”一类的提示时终止运行，交给用户处理。"""
    words = "".join(re.sub(r"\s+", "", hit.text) for hit in hits if 180 <= hit.x <= 1400 and 130 <= hit.y <= 800)
    if "装备" not in words:
        return
    if any(text in words for text in ("装备已满", "装备已经满", "装备已达到上限")):
        raise EquipmentFull()
    if any(text in words for text in ("未满", "未达到上限", "未达上限")):
        return
    inventory = any(text in words for text in ("仓库", "背包", "装备数量", "持有装备", "装备栏", "装备空间"))
    full = any(text in words for text in ("已满", "已达上限", "达到上限", "超过上限", "空间不足", "容量不足", "格子不足"))
    if inventory and full:
        raise EquipmentFull()


@dataclass(frozen=True)
class Card:
    """使魔探险列表里的一张卡片。state 为 selectable（可选使魔）、running（进行中）或 unknown。"""

    name: str
    state: str
    duration: int | None = None
    remaining: int | None = None
    button: Hit | None = None


def _seconds(label: str, hits: list[Hit]) -> int | None:
    times = []
    for hit in hits:
        match = re.fullmatch(label + r":?(\d{1,2}):([0-5]\d):([0-5]\d)", re.sub(r"\s+", "", hit.text).replace("：", ":"))
        if match:
            hours, minutes, seconds = map(int, match.groups())
            times.append(3600 * hours + 60 * minutes + seconds)
    return times[0] if len(times) == 1 else None


def parse_cards(hits: list[Hit]) -> list[Card]:
    """从整帧识别结果里解析探险卡片。标题在左侧标题栏中部，等级和特色标签在它外面；
    坐标跟着标题走，被裁掉的卡片不会借用下一张的状态。"""
    titles = [h for h in hits if 360 <= h.x <= 585 and h.x + h.width <= 790 and 252 <= h.y and h.y + h.height <= 872
              and re.search(r"[\u3400-\u9fff]", h.text)]
    cards = []
    for title in sorted(titles, key=lambda h: h.y):
        if any(other is not title and abs(other.y - title.y) < 45 for other in titles):
            continue
        name = re.sub(r"\s+", "", title.text)
        header = [h for h in hits if 1000 <= h.x <= 1260 and abs(h.y - title.y) <= 24]
        body = [h for h in hits if 80 <= h.y - title.y <= 150 and h.y + h.height <= 872]
        duration = _seconds("需要时间", header)
        remaining = _seconds("剩余时间", [h for h in body if 640 <= h.x <= 890])
        buttons = [h for h in body if 1150 <= h.x <= 1320 and h.text.strip() == "点击选择使魔"]
        if duration and len(buttons) == 1 and remaining is None:
            cards.append(Card(name, "selectable", duration=duration, button=buttons[0]))
        elif remaining is not None and duration is None and not buttons:
            cards.append(Card(name, "running", remaining=remaining))
        else:
            cards.append(Card(name, "unknown", duration=duration))
    return cards


def selected_card(cards: list[Card], button: Hit) -> Card | None:
    """把右列局部识别里的“点击选择使魔”按钮对应回整帧解析出的那一行。"""
    if button.text.strip() != "点击选择使魔":
        return None
    matches = [card for card in cards if card.button is not None
               and abs(card.button.x - button.x) <= 35 and abs(card.button.y - button.y) <= 25]
    if len(matches) != 1 or sum(card.name == matches[0].name for card in cards) != 1:
        return None
    return matches[0]


def freshly_running(cards: list[Card], previous: Card, elapsed: float) -> Card | None:
    """确认刚选中的任务现在带着与这次派遣相符的倒计时。"""
    if previous.state != "selectable" or not previous.duration or elapsed < 0:
        return None
    matches = [card for card in cards if card.name == previous.name]
    if len(matches) != 1:
        return None
    current = matches[0]
    if current.state == "running" and current.remaining is not None and 0 <= previous.duration - current.remaining <= elapsed + 3:
        return current
    return None


class Game:
    def __init__(self, runner):
        self.runner = runner
        self.device = runner.device
        self.log = runner.log
        self.sleep = runner.sleep
        self._receipt_closing = False
        # 滚动检查在滑动之后截的那一帧：紧接着的页面读取直接复用；之后任何截图或输入都让它作废。
        self._after_scroll: Frame | None = None

    def tap(self, x: float, y: float, wait: float = 0.65) -> None:
        self._after_scroll = None
        self.runner.tap(x, y, wait)

    def swipe(self, x1: float, y1: float, x2: float, y2: float, duration_ms: int = 450, wait: float = 0.55) -> None:
        self._after_scroll = None
        self.runner.swipe(x1, y1, x2, y2, duration_ms, wait)

    # ---- 看画面 ----

    def _screen(self, *, recover_transport: bool = True) -> Frame:
        """截屏并归一到 1600×900。战斗中由调用方自己处理断线重连，截图不再自行重连。"""
        self.runner._check_cancel()
        self.runner.last_decision_frame = None
        started = time.monotonic()
        png = self.device.screen() if recover_transport else self.device.screen(recover_transport=False)
        timings.add("screenshot", time.monotonic() - started)
        self._after_scroll = None
        with Image.open(io.BytesIO(png)) as shot:
            if abs(shot.width / shot.height - 16 / 9) > 0.03:
                raise RuntimeError("游戏流程需要横屏 16:9 画面")
            # 只缩放、不重新编码：之后的识别都直接裁剪解码后的像素，重新编码只会在每个读取方手里再解码一次。
            frame = Frame(png) if shot.size == (1600, 900) else Frame(image=shot.convert("RGB").resize((1600, 900)))
        self.runner.last_decision_frame = frame
        return frame

    def _region(self, frame: Frame, box: tuple[int, int, int, int], score: float) -> list[Hit]:
        left, top, right, bottom = box
        return read_text(frame, (left / 1600, top / 900, right / 1600, bottom / 900), min_score=score)

    def _hits(self, box: tuple[int, int, int, int] = FULL, *, score: float = 0.75, frame: Frame | None = None,
              recover_transport: bool = True) -> list[Hit]:
        """整帧识别（顺便检查装备已满提示）；给了 box 时再对这一区域单独识别，坐标更准。"""
        self.runner._check_cancel()
        source = frame if frame is not None else self._screen(recover_transport=recover_transport)
        full = read_text(source, min_score=score)
        check_equipment(full)
        return full if box == FULL else self._region(source, box, score)

    def _text(self, needle: str, box: tuple[int, int, int, int] = FULL) -> Hit | None:
        return find_text(self._hits(box), needle)

    def _click(self, needle: str, box: tuple[int, int, int, int] = FULL, *, missing: str = "fail",
               aliases: tuple[str, ...] = ()) -> bool:
        """找到文字并点击其中心；最多看四帧。aliases 是同一段文字的其它读法（例如细笔画的“一”被读丢），只在这一帧原样没找到时才找。"""
        hit = None
        for _ in range(4):
            hits = self._hits(box)
            hit = find_text(hits, needle)
            if hit is None:
                hit = next((found for alias in aliases if (found := find_text(hits, alias)) is not None), None)
            if hit is not None:
                break
            self.sleep(0.6)
        if hit is None:
            if missing == "skip":
                raise SkipTask(f"当前页面未找到“{needle}”")
            if missing == "continue":
                return False
            raise RuntimeError(f"当前页面未找到“{needle}”")
        self.tap(*center(hit))
        return True

    def _asset(self, frame: Frame, image: str, region: tuple[float, float, float, float], threshold: float = 0.94):
        """在画面里找内置的识别图片。"""
        return find_image(frame, ASSETS, image, region=region, threshold=threshold)

    @staticmethod
    def _tabs_visible(tabs: list[Hit]) -> bool:
        return sum(find_text(tabs, label) is not None for label in ("主线", "活动", "挑战")) >= 2

    # ---- 通用弹层 ----

    @staticmethod
    def _result_header(hits: list[Hit]) -> bool:
        return find_text([h for h in hits if 680 <= h.x <= 1000 and 120 <= h.y <= 200], "战斗结算") is not None

    def _result_button(self, hits: list[Hit]) -> Hit | None:
        """结算页的确定按钮：必须和“战斗结算”标题同帧出现，且有其他结算页特征。"""
        confirm = [h for h in hits if 700 <= h.x <= 1170 and 700 <= h.y <= 825 and h.text.strip() == "确定"]
        if len(confirm) != 1 or not self._result_header(hits):
            return None
        buttons = [h for h in hits if 700 <= h.x <= 1170 and 730 <= h.y <= 805]
        quick_result = any(680 <= h.x <= 1120 and 205 <= h.y + h.height // 2 <= 745
                           and re.search(r"第\s*\d+\s*次\s*快捷战斗结果", h.text) for h in hits)
        stats = [h for h in hits if 690 <= h.x <= 1120 and 195 <= h.y <= 310]
        scored = sum(find_text(stats, label) is not None for label in ("挑战时间", "受击次数", "最大连击", "本次积分")) >= 3
        return confirm[0] if quick_result or scored or find_text(buttons, "再次挑战") else None

    def _dismiss_result(self, hits: list[Hit]) -> bool:
        button = self._result_button(hits)
        if button is None:
            return False
        self.tap(*center(button), 1.0)
        self.log("已确认战斗结算，返回关卡地图")
        return True

    @staticmethod
    def _receipt_close(hits: list[Hit]) -> tuple[int, int] | None:
        """奖励回执的关闭位置：旧版点右上空白，紧凑版点它自己标注的空白处。"""
        rewards = find_text(hits, "已领取以下奖励")
        if rewards is None:
            return None
        if rewards.y < 150:
            return RECEIPT_BACKDROP
        titles = [h for h in hits if re.sub(r"\s+", "", h.text) == "已领取以下奖励"]
        for title in titles:
            title_x = title.x + title.width // 2
            if not (600 <= title_x <= 1000 and 150 <= title.y <= 320):
                continue
            for hint in hits:
                x = hint.x + hint.width // 2
                if (450 <= hint.y <= 800 and abs(x - title_x) <= 100
                        and re.sub(r"\s+", "", hint.text).strip("()（）") == "点击空白处关闭"):
                    return x, hint.y + hint.height // 2
        return None

    def _dismiss_closed_activity(self, hits: list[Hit]) -> bool:
        """关闭“不在活动时间内”提示，并确认回到了关卡列表。"""
        if not any(h.text.strip() == "不在活动时间内" and 610 <= h.x <= 760 and 265 <= h.y <= 330 for h in hits):
            return False
        body = "".join(h.text for h in hits if 500 <= h.x <= 1050 and 350 <= h.y <= 470)
        buttons = [h for h in hits if 510 <= h.x <= 1050 and 505 <= h.y <= 600]
        if ("不在活动时间内" not in body or "开放时间" not in body or len(buttons) != 1
                or buttons[0].text.strip() != "确定" or not 710 <= buttons[0].x <= 840):
            raise NavigationError("活动时间提示的正文或按钮未确认，已停止导航")
        self.tap(*center(buttons[0]), 0.8)
        for _ in range(5):
            page = self._hits()
            tabs = [h for h in page if 35 <= h.x < 185 and 175 <= h.y < 490]
            if not find_text(page, "不在活动时间内") and self._tabs_visible(tabs):
                self.log("已关闭活动时间提示并确认返回关卡列表")
                return True
            self.sleep(0.5)
        raise NavigationError("关闭活动时间提示后未能确认返回关卡列表")

    @staticmethod
    def _expiring_tokens(hits: list[Hit]) -> bool:
        title = re.sub(r"\s+", "", "".join(h.text for h in hits if 420 <= h.x <= 1180 and 170 <= h.y <= 340))
        return all(token in title for token in ("活动代币", "销毁", "尽快使用"))

    def _dismiss_expiring_tokens(self, hits: list[Hit]) -> bool:
        if not self._expiring_tokens(hits):
            return False
        area = [h for h in hits if 650 <= h.x <= 950 and 540 <= h.y <= 700]
        buttons = [h for h in area if re.sub(r"\s+", "", h.text) == "确认"]
        cancels = [h for h in area if re.sub(r"\s+", "", h.text) == "取消"]
        if len(buttons) != 1 or cancels:
            raise NavigationError("检测到活动代币即将销毁提示，但确认按钮未唯一识别，已停止导航")
        self.log("检测到活动代币即将销毁提示，点击确认关闭")
        self.tap(*center(buttons[0]), 1.0)
        for _ in range(4):
            if not self._expiring_tokens(self._hits()):
                self.log("已确认活动代币销毁提示关闭")
                return True
            self.sleep(0.5)
        raise NavigationError("点击确认后活动代币销毁提示仍未关闭，已停止导航")

    def _dismiss_notice(self, hits: list[Hit]) -> bool:
        """关闭挡路的说明层：代币销毁提示、奖励回执、活动奖励送达提示。其他弹窗不动。"""
        if self._dismiss_expiring_tokens(hits):
            return True
        close = self._receipt_close(hits)
        if close is not None:
            # 回执淡出期间不重复点击。
            if self._receipt_closing:
                self.sleep(0.5)
            else:
                self._receipt_closing = True
                self.log("关闭已领取奖励展示")
                self.tap(*close, 1.0)
            return True
        self._receipt_closing = False
        dialog = [h for h in hits if 480 <= h.x <= 1100 and 240 <= h.y <= 650]
        words = "".join(h.text for h in dialog)
        # 恢复导航时，只允许这一条说明性提示使用确定按钮。
        if all(word in words for word in ("提示", "未领取", "活动奖励", "背包")):
            confirm = next((h for h in dialog if h.text.strip() == "确定" and 650 <= h.x <= 900 and 535 <= h.y <= 640), None)
            if confirm:
                self.log("关闭活动奖励送达背包提示")
                self.tap(*center(confirm), 1.0)
                return True
        return False

    def _card(self, frame: Frame) -> tuple[str, int, int] | None:
        """遮挡导航的登录弹窗（活动宣传卡片或游戏公告）。"""
        for image, region, label in (("navigation_close.png", (0.65, 0.08, 0.95, 0.5), "活动宣传卡片"),
                                     ("navigation_announcement_close.png", (0.8, 0, 1, 0.25), "游戏公告")):
            close = self._asset(frame, image, region)
            if close:
                return label, close[0], close[1]
        return None

    def _dismiss_card(self, frame: Frame | None = None) -> bool:
        card = self._card(frame if frame is not None else self._screen())
        if card is None:
            return False
        self._close_card(card)
        return True

    def _close_card(self, card: tuple[str, int, int]) -> None:
        self.log(f"关闭遮挡导航的{card[0]}")
        self.tap(card[1], card[2], 1.0)

    def _leave_maze(self, hits: list[Hit], frame: Frame) -> bool:
        """误入空想迷域的角色列表时点返回。"""
        if not any(h.text.strip() == "空想迷域" and 110 <= h.x <= 180 and h.y < 60 for h in hits):
            return False
        if sum("赋格等级" in h.text and 150 <= h.y < 800 for h in hits) < 2:
            return False
        back = self._asset(frame, "maze_back.png", (0.02, 0, 0.09, 0.1))
        if back is None:
            return False
        self.log("识别到空想迷域角色列表，点击返回并重新确认导航页面")
        self.tap(back[0], back[1], 1.5)
        return True

    @staticmethod
    def _spring_title(hits: list[Hit]) -> bool:
        return any(h.text.strip() == "揭秘狐妖汤" and 1280 <= h.x < 1510 and 145 <= h.y < 225 for h in hits)

    def _leave_spring_guide(self, hits: list[Hit], frame: Frame) -> bool:
        """退出温泉活动的翻页教程。"""
        if not any(h.text.strip() == "下一条" and 1350 <= h.x <= 1510 and 700 <= h.y <= 800 for h in hits):
            return False
        paginated = any(re.fullmatch(r"[1-6]\s*[/／]\s*6", h.text.strip()) and 1380 <= h.x <= 1510 and 640 <= h.y <= 710
                        for h in hits)
        if not paginated or not self._spring_title(hits):
            raise NavigationError("出现下一条提示，未确认温泉活动教程，已停止导航")
        back = self._asset(frame, "tutorial_back.png", (0.01, 0.03, 0.10, 0.15), 0.95)
        if not back:
            raise NavigationError("未识别温泉活动教程的返回箭头，已停止导航")
        self.tap(back[0], back[1], 1.0)
        for _ in range(5):
            screen = self._hits()
            if not find_text(screen, "下一条"):
                tabs = [h for h in screen if 35 <= h.x < 185 and 175 <= h.y < 490]
                nav = [h for h in screen if 750 <= h.x < 1010 and 70 <= h.y < 130]
                if self._tabs_visible(tabs) or (find_text(nav, "首页") and find_text(nav, "战斗")):
                    self.log("已退出温泉活动教程并确认游戏导航")
                    return True
            self.sleep(0.5)
        raise NavigationError("退出温泉活动教程后未确认游戏导航")

    def _home(self) -> None:
        """回到首页，并确认首页页签处于激活状态。"""
        clicked = closed_result = False
        for _ in range(8):
            frame = self._screen()
            hits = self._hits(frame=frame)
            if self._leave_spring_guide(hits, frame):
                continue
            if self._result_header(hits):
                if closed_result or not self._dismiss_result(hits):
                    self.sleep(0.5)
                else:
                    closed_result = True
                continue
            closed_result = False
            if self._dismiss_closed_activity(hits):
                continue
            modal = [h for h in hits if 300 <= h.x <= 1300 and 220 <= h.y <= 730]
            words = "".join(h.text for h in modal)
            if find_text(modal, "取消") and "体力" in words and any(
                    token in words for token in ("水晶", "钻石", "双倍体力", "将消耗")):
                self._cancel_exchange(modal, "返回首页前关闭体力兑换提示")
                continue
            if self._dismiss_notice(hits) or self._dismiss_card(frame) or self._leave_maze(hits, frame):
                continue
            hit = next((h for h in hits if "首页" in h.text and 750 <= h.x <= 890 and 70 <= h.y < 130), None)
            if hit:
                active = self._asset(frame, "home_active.png", (0.47, 0, 0.56, 0.15))
                # 任务面板也会高亮首页；要先点一次回到角色界面，调用方才能打开它的菜单。
                task_panel = len(self._task_tabs(hits)) >= 2
                if active and clicked and not task_panel:
                    return
                self.tap(*center(hit), 2.5)
                clicked = True
                continue
            # 全屏章节用小房子图标代替顶部菜单：先点它回到关卡选择页，再走正常的首页页签。
            home = self._asset(frame, "navigation_home.png", (0.075, 0.015, 0.16, 0.13))
            if home:
                self.log("通过章节首页图标恢复顶部导航")
                self.tap(home[0], home[1], 1.5)
                continue
            self.sleep(0.6)
        raise NavigationError("未确认顶部首页入口或首页激活状态，已停止导航")

    def dismiss_login_popups(self, options: dict) -> dict:
        """关闭登录后遮挡界面的活动卡片和公告；连续两帧没有卡片即结束。"""
        closed = absent = 0
        previous = pending = None
        for _ in range(50):
            frame = self._screen()
            card = self._card(frame)
            if card is None:
                absent += 1
                if absent == 2:
                    closed += int(previous is not None)
                    message = f"已关闭 {closed} 个登录弹窗" if closed else "已检查，未发现登录弹窗"
                    self.log(message)
                    return {"closed": closed, "message": message}
                self.sleep(0.4)
                continue
            absent = 0
            body = frame.image.crop((430, 240, 1170, 620)).convert("L").resize((32, 18))
            if previous is not None:
                last_label, last_body = previous
                if card[0] == last_label:
                    # 同一张卡片：等它消失或内容稳定下来，不在原地连点。
                    if ImageStat.Stat(ImageChops.difference(last_body, body)).mean[0] < 22:
                        pending = None
                        self.sleep(0.4)
                        continue
                    if pending is None or ImageStat.Stat(ImageChops.difference(pending, body)).mean[0] >= 8:
                        pending = body
                        self.sleep(0.4)
                        continue
                closed += 1
                if closed >= 7:
                    raise NavigationError("已关闭 7 个登录弹窗，仍有卡片遮挡")
            self._close_card(card)
            previous = (card[0], body)
            pending = None
        raise NavigationError(f"已确认关闭 {closed} 个登录弹窗，剩余卡片状态未确认")

    def _shop(self) -> None:
        self._home()
        self.tap(1240, 68, 1.5)
        for _ in range(5):
            if self._text("礼包商店", (160, 145, 1440, 410)):
                return
            self.sleep(0.7)
        raise RuntimeError("未进入商店首页")

    def _tasks(self, tab: str) -> None:
        """打开首页左侧任务面板的指定页签。"""
        tabs = self._task_tabs(self._hits())
        if len(tabs) < 2:
            self._home()
            self.tap(65, 205, 1.5)
            for _ in range(4):
                tabs = self._task_tabs(self._hits())
                if len(tabs) >= 2 and tab in tabs:
                    break
                self.sleep(0.6)
        if len(tabs) < 2:
            raise RuntimeError("未进入首页任务页面")
        if tab not in tabs:
            raise RuntimeError(f"首页任务页面未识别到“{tab}”页签")
        self.tap(*center(tabs[tab]))

    @staticmethod
    def _task_tabs(hits: list[Hit]) -> dict[str, Hit]:
        sidebar = [h for h in hits if h.x < 170 and 250 <= h.y < 600]
        return {label: hit for label in TASK_TABS if (hit := find_text(sidebar, label)) is not None}

    def _battle_picker(self, *, require_bonus_stamina: bool = False) -> None:
        """回到首页后进入战斗关卡选择页，并确认它的页签可见。"""
        self._home()
        if require_bonus_stamina:
            self._bonus_stamina()
        self.tap(955, 70, 1.5)
        home_retries = 0
        guide_closed = tab_tried = castle_tried = False
        for _ in range(12):
            # 活动选择页右侧的图案和关卡地图的重置按钮位置重合，盲点可能误入别的活动。
            shot = self._screen()
            full = self._hits(frame=shot, score=0.6)
            frame = shot
            if self._leave_spring_guide(full, frame):
                guide_closed = True
                continue
            if self._dismiss_closed_activity(full):
                continue
            tabs = [h for h in full if 35 <= h.x < 185 and 175 <= h.y < 490]
            if not self._tabs_visible(tabs):
                tabs = self._region(shot, (35, 175, 185, 490), 0.6)
            if self._tabs_visible(tabs):
                return
            hits = [h for h in full if h.score >= 0.75]
            spring_map = self._spring_title(hits)
            if spring_map and guide_closed and not tab_tried:
                nav = [h for h in hits if 900 <= h.x < 1010 and 70 <= h.y < 130]
                battle = next((h for h in nav if h.text.strip() == "战斗"), None)
                if battle and self._asset(frame, "battle_active.png", (0.56, 0, 0.65, 0.15), 0.95):
                    tab_tried = True
                    self.tap(*center(battle), 1.5)
                    continue
            if self._dismiss_notice(hits) or self._dismiss_card(frame) or self._leave_maze(hits, frame):
                continue
            reset = None
            # 带剩余时间标签的活动页（如崩坏之塔）把重置按钮挤向左下，城堡约在 x 1208–1267、y 211–256；区域要同时盖住两种位置。
            for image in ("battle_reset.png", "battle_reset_compact.png"):
                reset = self._asset(frame, image, (0.72, 0.16, 1, 0.3))
                if reset:
                    break
            # 相关匹配也可能命中深色弹窗后面的白色城堡；中心像素是亮的才能点。
            if reset and min(frame.pixels[reset[1], reset[0]]) >= 195:
                if spring_map:
                    if castle_tried:
                        self.sleep(0.5)
                        continue
                    castle_tried = True
                self.tap(reset[0], reset[1], 0.8)
                continue
            home = self._asset(frame, "home_active.png", (0.47, 0, 0.56, 0.15))
            if home and home_retries < 3:
                # 和上面温泉教程的分支一样，直接用整帧识别的结果：按原尺寸检测时，没选中的“战斗”页签
                # 在小区域里认不出来（真实画面 4 帧里 0 次），整帧里一直认得出；顺带省一次识别。
                nav = [h for h in hits if 900 <= h.x + h.width // 2 <= 1020 and 70 <= h.y < 135]
                battle = next((h for h in nav if h.text.strip() == "战斗"), None)
                if battle:
                    home_retries += 1
                    self.log(f"仍停留首页，重新进入战斗页面（{home_retries}/3）")
                    self.tap(*center(battle), 1.5)
                    continue
            self.sleep(0.7)
        raise NavigationError("未确认战斗关卡选择页面，已停止以避免误入其他活动")

    # ---- 启动与登录 ----

    def _startup_prompt(self, hits: list[Hit]) -> str | None:
        """识别启动时的协议和更新提示，返回 agreement、update、updating 或 None。"""
        words = "".join(re.sub(r"\s+", "", hit.text) for hit in hits)
        agreement = any(token in words for token in (
            "用户协议", "隐私政策", "隐私协议", "服务协议", "授权声明", "隐私保护提示", "权限申请"))
        update = any(token in words for token in (
            "资源更新", "版本更新", "游戏更新", "更新资源", "更新包", "新版本", "资源下载", "检测到新资源")) or (
            "资源包大小" in words and "下载" in words)
        if agreement:
            labels, kind = {"同意", "同意并继续", "同意并进入", "同意并接受", "接受", "允许", "同意并授权"}, "agreement"
        elif update:
            labels, kind = {"确定", "确认", "更新", "立即更新", "开始更新", "下载", "立即下载", "开始下载", "安装", "快给我下"}, "update"
        else:
            return None
        buttons = [hit for hit in hits if re.sub(r"\s+", "", hit.text) in labels]
        if len(buttons) == 1:
            self.log("检测到协议授权，自动同意" if agreement else "检测到游戏更新，自动确认更新")
            self.tap(*center(buttons[0]), 1)
            return kind
        if update and any(token in words for token in ("下载中", "正在下载", "更新中", "正在更新", "解压", "下载进度")):
            return "updating"
        return None

    def enter_game(self, options: dict) -> None:
        entered = False
        # 启动步骤里那段固定等待也算在这份预算里。
        deadline = time.monotonic() + 105
        waited_update = False
        while time.monotonic() < deadline:
            hits = self._hits()
            prompt = self._startup_prompt(hits)
            if prompt is not None:
                if prompt in ("update", "updating") and not waited_update:
                    self.log("等待游戏更新完成，最多等待 15 分钟")
                    deadline = time.monotonic() + 900
                    waited_update = True
                self.sleep(1)
                continue
            if (any("首页" in hit.text and 750 <= hit.x <= 900 and hit.y < 135 for hit in hits)
                    or self._birthday_stage(hits) or self._login_page(hits)):
                self.log("已进入游戏")
                return
            if find_text(hits, "选择服务器"):
                previous = find_text(hits, "上次登录")
                if previous is None:
                    raise RuntimeError("没有上次登录服务器，请先在模拟器选择一次服务器")
                enter = next((hit for hit in hits if hit.text.strip() == "进入"
                              and hit.x > 1000 and 0 <= hit.y - previous.y < 150), None)
                if enter is None:
                    raise RuntimeError("未找到上次登录服务器的进入按钮")
                if not entered:
                    self.tap(*center(enter), 2)
                    entered = True
            elif find_text(hits, "验证码") or find_text(hits, "账号密码"):
                raise RuntimeError("游戏需要登录验证，请在模拟器完成后再运行")
            elif find_text(hits, "屏幕继续"):
                self.tap(800, 835, 2)
            self.sleep(1)
        raise RuntimeError("游戏更新或进入游戏超时，请检查模拟器中的更新、登录或加载提示")

    @staticmethod
    def _birthday_stage(hits: list[Hit]) -> str | None:
        """角色生日页面：wish 是祝福页，claim 是领奖页。"""
        message = "".join(re.sub(r"\s+", "", hit.text) for hit in hits if 480 <= hit.x <= 1100 and 240 <= hit.y <= 350)
        if "有你的祝福" in message and "开心" in message:
            return "claim"
        titles = "".join(hit.text.upper() for hit in hits if 750 <= hit.x <= 1550 and 180 <= hit.y <= 480)
        dated = any(750 <= hit.x <= 1250 and 450 <= hit.y <= 600
                    and re.fullmatch(r"\s*\d{1,2}\s*/\s*\d{1,2}\s*", hit.text) for hit in hits)
        return "wish" if "HAPPY" in titles and "BIRTHDAY" in titles and dated else None

    @staticmethod
    def _login_page(hits: list[Hit]) -> str | None:
        """签到或连登奖励页的名称；不是奖励页返回 None。"""
        titles = [hit.text for hit in hits if 400 <= hit.x <= 1100 and 200 <= hit.y <= 340]
        days = [hit for hit in hits if 330 <= hit.x <= 1250 and 400 <= hit.y <= 550
                and re.fullmatch(r"第[一二三四五六七八九十\d]+天", hit.text.strip())]
        if len(days) < 2:
            return None
        for title in titles:
            if "每日签到" in title:
                return "每日签到"
            if any(token in title for token in ("连登", "连续登录", "连续登陆")):
                return re.sub(r"连登|连续登[录陆]", "连续登录", re.sub(r"\s+", "", title))
        return None

    def claim_login_rewards(self, options: dict) -> dict:
        """依次领取每日签到、连登奖励和角色生日奖励。"""
        claimed: list[str] = []
        pending = None
        home_frames = 0
        next_page = None
        waiting = 0
        birthday_done: set[str] = set()
        for _ in range(40):
            self.runner._check_cancel()
            shot = self._screen()
            hits = self._hits(frame=shot)
            if self._dismiss_notice(hits):
                if pending and self._receipt_close(hits) is not None:
                    claimed.append(pending)
                    self.log(f"已确认领取：{pending}")
                    pending = None
                home_frames, next_page = 0, None
                continue
            birthday = self._birthday_stage(hits)
            page = "角色生日奖励" if birthday else self._login_page(hits)
            if pending and page is not None and page != pending:
                # 领取后出现了另一页奖励：再读一帧确认它稳定，才算上一页领取成功。
                if next_page != page:
                    next_page, home_frames = page, 0
                    self.sleep(0.6)
                    continue
                claimed.append(pending)
                self.log(f"已确认领取：{pending}")
                pending, waiting = None, 0
            next_page = None
            if page is not None:
                home_frames = 0
            if birthday:
                if birthday in birthday_done or page in claimed:
                    waiting += 1
                    if waiting >= 8:
                        raise RuntimeError("角色生日奖励操作后页面未变化，停止重复点击")
                    self.sleep(0.6)
                    continue
                label = "生日快乐" if birthday == "wish" else "领取"
                buttons = [hit for hit in hits if hit.text.strip() == label and (
                    1000 <= hit.x <= 1350 and 600 <= hit.y <= 730 if birthday == "wish"
                    else 650 <= hit.x <= 900 and 520 <= hit.y <= 620)]
                if len(buttons) != 1:
                    waiting += 1
                    if waiting >= 8:
                        raise RuntimeError(f"已识别角色生日奖励，但未确认{label}按钮")
                    self.sleep(0.6)
                    continue
                self.log("送上角色生日祝福" if birthday == "wish" else "领取角色生日奖励")
                self.tap(*center(buttons[0]), 1)
                birthday_done.add(birthday)
                if birthday == "claim":
                    pending = page
                waiting = 0
                continue
            if page is not None:
                if pending or page in claimed:
                    waiting += 1
                    if waiting >= 8:
                        raise RuntimeError(f"{page}领取后页面未消失，停止重复点击")
                    self.sleep(0.6)
                    continue
                buttons = [hit for hit in hits if hit.text.strip() == "领取" and 1050 <= hit.x <= 1300 and 560 <= hit.y <= 700]
                if len(buttons) == 1:
                    self.log(f"领取{page}奖励")
                    self.tap(*center(buttons[0]), 1)
                    pending, waiting = page, 0
                else:
                    waiting += 1
                    if waiting >= 8:
                        raise RuntimeError(f"已识别{page}，但未确认领取按钮")
                    self.sleep(0.6)
                continue
            top = [hit for hit in hits if 70 <= hit.y < 130]
            tabs = {hit.text.strip() for hit in top if 120 <= hit.x <= 1000}
            if len(tabs & {"活动公告", "祈愿公告", "系统公告"}) >= 2:
                # 公告可能紧跟着领取出现；只有之后稳定的首页或奖励页才能确认待定的登录奖励。
                home_frames = 0
                if not self._dismiss_card(shot):
                    self.sleep(0.6)
                continue
            visible = False
            if any(hit.text.strip() == "首页" and 750 <= hit.x <= 890 for hit in top) and find_text(top, "战斗"):
                frame = shot
                if self._card(frame):
                    home_frames = 0
                    self.dismiss_login_popups({})
                    continue
                visible = self._asset(frame, "home_active.png", (0.47, 0, 0.56, 0.15)) is not None
            home_frames = home_frames + 1 if visible else 0
            if home_frames >= 3:
                if "wish" in birthday_done and "claim" not in birthday_done:
                    raise RuntimeError("已送上生日祝福，但未确认生日奖励领取弹窗")
                if pending:
                    claimed.append(pending)
                    self.log(f"已确认领取：{pending}")
                self.log(f"签到、连登与角色生日奖励处理完成，共领取 {len(claimed)} 份")
                return {"claimed": len(claimed), "pages": claimed}
            self.sleep(0.6)
        if pending:
            raise RuntimeError(f"已提交{pending}领取，但未确认领取结果")
        raise RuntimeError("每日登录奖励处理超过检查上限，未确认返回首页")

    # ---- 邮件 ----

    @staticmethod
    def _mailbox(hits: list[Hit]) -> bool:
        header = [h for h in hits if 1020 <= h.x <= 1560 and 125 <= h.y <= 225]
        return find_text(header, "体力领取") is not None and find_text(header, "一键领取") is not None

    @staticmethod
    def _mail_toolbar(hits: list[Hit]) -> bool:
        """领取回执会把工具栏压暗，OCR 还可能漏掉“一键领取”的第一个字。"""
        return (any(h.text.strip() == "体力领取" and 1020 <= h.x <= 1240 and 125 <= h.y <= 225 for h in hits)
                and any(h.text.strip() in ("一键领取", "键领取") and 1320 <= h.x <= 1560 and 125 <= h.y <= 225 for h in hits))

    @classmethod
    def _mail_receipt(cls, hits: list[Hit]) -> bool:
        return cls._mail_toolbar(hits) and any(
            h.text.strip() == "领取成功" and 690 <= h.x <= 790 and 240 <= h.y <= 300 for h in hits)

    @classmethod
    def _mail_empty_notice(cls, hits: list[Hit]) -> bool:
        return (cls._mail_toolbar(hits)
                and any(h.text.strip() == "提示" and 700 <= h.x <= 810 and 250 <= h.y <= 330 for h in hits)
                and any(h.text.strip() == "暂时没有消息" and 495 <= h.x <= 890 and 345 <= h.y <= 435 for h in hits))

    def claim_mail(self, options: dict) -> dict:
        self._home()
        for _ in range(8):
            hits = self._hits()
            if self._mailbox(hits):
                break
            messages = next((h for h in hits if h.text.strip() == "我的消息" and 650 <= h.x <= 1000 and 390 <= h.y <= 520), None)
            if messages:
                self.tap(*center(messages), 1)
                continue
            if self._dismiss_notice(hits) or self._dismiss_card():
                continue
            social = next((h for h in hits if h.text.strip() == "社交" and 1280 <= h.x <= 1450 and 40 <= h.y <= 140), None)
            if social:
                self.tap(*center(social), 1.5)
            else:
                self.sleep(0.6)
        else:
            raise RuntimeError("未确认我的消息邮箱页面，未领取邮件")
        buttons = [h for h in hits if h.text.strip() == "一键领取" and 1320 <= h.x <= 1560 and 125 <= h.y <= 225]
        if len(buttons) != 1:
            raise RuntimeError("未确认邮箱的一键领取按钮，未领取邮件")
        self.tap(*center(buttons[0]), 0.2)
        claimed = notice_closed = False
        stable = 0
        for _ in range(12):
            hits = self._hits()
            if self._mail_empty_notice(hits):
                stable = 0
                confirms = [h for h in hits if h.text.strip() == "确定" and 680 <= h.x <= 870 and 490 <= h.y <= 610]
                if len(confirms) == 1 and not notice_closed:
                    self.tap(*center(confirms[0]), 0.6)
                    notice_closed = True
                else:
                    self.sleep(0.5)
                continue
            if self._mail_receipt(hits):
                self.log("关闭邮箱领取成功弹窗")
                self.tap(1510, 740, 1.0)
                claimed, stable = True, 0
                continue
            if self._dismiss_notice(hits):
                claimed = claimed or self._receipt_close(hits) is not None
                stable = 0
                continue
            # 没有可领附件时游戏只会继续显示邮箱。要反复确认这一页，
            # 而不是把缺少回执或无关弹窗当作空邮箱。
            stable = stable + 1 if self._mailbox(hits) else 0
            if stable >= 4:
                self._home()
                if claimed:
                    self.log("邮件附件领取完成")
                    return {"claimed": True}
                if notice_closed or any(find_text(hits, text) for text in ("暂无邮件", "没有邮件", "没有可领取附件")):
                    raise SkipTask("邮箱没有可领取附件")
                raise SkipTask("邮箱已稳定返回，未见本次附件领取回执")
            self.sleep(0.5)
        raise RuntimeError("邮件领取后未回到邮箱，未确认处理结果")

    # ---- 社团 ----

    @staticmethod
    def _guild_info(hits: list[Hit]) -> bool:
        labels = [h for h in hits if 550 <= h.x <= 1350 and 250 <= h.y <= 500]
        return find_text(labels, "社团名") is not None and find_text(labels, "成员数") is not None

    @staticmethod
    def _guild_reward_dialog(hits: list[Hit]) -> bool:
        title = "".join(h.text for h in hits if 500 <= h.x <= 1100 and 150 <= h.y <= 300)
        return "昨日社团" in title and "贡献奖励" in title

    @staticmethod
    def _guild_success(hits: list[Hit]) -> bool:
        message = "".join(h.text for h in hits if 450 <= h.x <= 1100 and 300 <= h.y <= 480)
        return "奖励领取成功" in message and any("社团宣言" in h.text or "活跃度" in h.text for h in hits)

    def claim_guild_daily(self, options: dict) -> dict:
        hits = self._hits()
        # 上次可能停在成功提示或领取弹窗上：接着处理，不重复提交。
        resuming = self._guild_success(hits)
        if not resuming and not self._guild_reward_dialog(hits):
            self._home()
            for _ in range(8):
                hits = self._hits()
                if self._guild_info(hits) or self._guild_reward_dialog(hits):
                    break
                if any(any(word in h.text for word in ("尚未加入社团", "未加入任何社团", "未加入社团"))
                       for h in hits if 200 <= h.x <= 1400 and 150 <= h.y <= 800):
                    self._home()
                    raise SkipTask("尚未加入社团，跳过社团每日奖励")
                entry = next((h for h in hits if h.text.strip() == "我的社团" and 700 <= h.x <= 1020 and 240 <= h.y <= 370), None)
                if entry:
                    self.tap(*center(entry), 1.5)
                    continue
                if self._dismiss_notice(hits) or self._dismiss_card():
                    continue
                social = next((h for h in hits if h.text.strip() == "社交" and 1280 <= h.x <= 1450 and 40 <= h.y <= 140), None)
                if social:
                    self.tap(*center(social), 1.5)
                else:
                    self.sleep(0.6)
            else:
                raise RuntimeError("未确认我的社团信息页面，未领取社团奖励")
        opened = submitted = resuming
        acknowledged = False
        for _ in range(16):
            self.runner._check_cancel()
            if self._guild_reward_dialog(hits):
                if not submitted:
                    buttons = [h for h in hits if h.text.strip() == "领取" and 580 <= h.x <= 800 and 550 <= h.y <= 720]
                    if len(buttons) != 1:
                        raise RuntimeError("未确认社团贡献奖励弹窗的领取按钮")
                    self.log("领取昨日社团贡献奖励")
                    self.tap(*center(buttons[0]), 0.6)
                    submitted = True
            elif submitted and self._guild_success(hits):
                if not acknowledged:
                    buttons = [h for h in hits if h.text.strip() == "确定" and 650 <= h.x <= 900 and 500 <= h.y <= 620]
                    if len(buttons) != 1:
                        raise RuntimeError("已收到社团奖励，但未确认成功提示的确定按钮")
                    self.tap(*center(buttons[0]), 0.6)
                    acknowledged = True
            elif submitted and self._dismiss_notice(hits):
                pass
            elif self._guild_info(hits):
                status = [h for h in hits if 1100 <= h.x <= 1350 and 500 <= h.y <= 625]
                states = {h.text.strip() for h in status} & {"可领", "已领", "已领取", "不可领", "明日再来"}
                if len(states) == 1 and "可领" not in states:
                    label = next(iter(states))
                    if not submitted:
                        self._home()
                        raise SkipTask(f"社团每日奖励当前状态为「{label}」，跳过领取")
                    # “不可领”“明日再来”单独出现不能说明领取成功，要配合成功提示或“已领”。
                    if acknowledged or label in ("已领", "已领取"):
                        evidence = "社团弹窗显示「奖励领取成功」" if acknowledged else f"社团页显示「{label}」"
                        self.log(f"已确认昨日社团贡献奖励领取成功：{evidence}")
                        self._home()
                        return {"claimed": True, "verification": evidence}
                buttons = [h for h in status if h.text.strip() == "可领"]
                if states == {"可领"} and len(buttons) == 1 and not opened and not submitted:
                    self.tap(*center(buttons[0]), 0.6)
                    opened = True
            self.sleep(0.5)
            hits = self._hits()
        if submitted:
            raise RuntimeError("已提交社团奖励领取，但未能核实领取结果，请查看失败截图")
        raise RuntimeError("未确认社团奖励可领取，未提交领取")

    # ---- 商店 ----

    @staticmethod
    def _refresh_status(hits: list[Hit]) -> tuple[int | None, str]:
        """共鸣屋剩余的免费刷新次数。免费次数和付费价格共用同一行标题，下方另有一行刷新倒计时。"""
        heading = re.sub(r"\s+", "", "".join(
            h.text for h in sorted((h for h in hits if 1010 <= h.x < 1330 and 145 <= h.y <= 193), key=lambda h: h.x)))
        if heading == "消耗1零时之种":
            return 0, heading
        count = re.fullmatch(r"剩余次数[:：]?(\d+)次?", heading)
        return (int(count[1]) if count else None), heading

    def refresh_resonance(self, options: dict) -> None:
        self._shop()
        self._click("崩坏屋", (1000, 175, 1450, 410))
        self._click("共鸣屋", (0, 240, 225, 520))
        remaining, before_label = self._refresh_status(self._hits((1010, 145, 1410, 235)))
        evidence = {"before": remaining, "before_label": before_label, "submitted": False}
        self.runner.details["refresh_resonance"] = evidence
        if remaining == 0:
            raise SkipTask("共鸣屋免费刷新次数已用尽，已跳过")
        if remaining is None:
            raise SkipTask("共鸣屋免费刷新次数无法识别，已跳过")
        self.log(f"共鸣屋剩余刷新次数 {remaining}")
        self.tap(1360, 190)
        # 裁剪范围避开商店的商品名和兑换价格，只留确认框。
        dialog = self._hits((500, 285, 1100, 610))
        body = "".join(h.text for h in dialog if h.text.strip() not in ("提示", "确认", "确定", "取消"))
        body = re.sub(r"[\s？?。！!]", "", body)
        free_refresh = re.compile(r"(?:你确定要进行免费刷新吗|(?:是否|确定|确认)?(?:使用|进行|消耗)?(?:(?:一|1)次)?免费刷新"
                                  r"(?:一次|商店|商品|共鸣屋)?(?:吗|么)?)")
        if not free_refresh.fullmatch(body):
            raise RuntimeError("未确认本次为免费刷新，未提交")
        buttons = [h for h in dialog if h.text.strip() == "确定" and h.y > 500]
        if len(buttons) != 1:
            raise RuntimeError("未找到唯一的免费刷新确认按钮")
        self.tap(*center(buttons[0]), 1.0)
        evidence["submitted"] = True
        previous = None
        for _ in range(4):
            after, label = self._refresh_status(self._hits((1010, 145, 1410, 235)))
            evidence.update(after=after, after_label=label)
            # 最后一次免费刷新之后标题会直接变成付费价格，要连续两帧一致才接受。
            if after == remaining - 1 and (label != "消耗1零时之种" or previous == label):
                return
            previous = label
            self.sleep(0.5)
        raise RuntimeError("刷新后剩余次数未准确减少一次，无法确认刷新成功")

    def free_gift(self, options: dict) -> None:
        self._shop()
        self._click("礼包商店", (420, 165, 860, 410))
        self._click("吼美礼包", (0, 245, 230, 550))
        card_hits: list[Hit] = []
        for _ in range(8):
            card_hits = self._hits((230, 180, 1500, 820))
            title = find_text(card_hits, "零时馈礼")
            if title and title.y <= 380:
                break
            if title:
                # 标题在下方说明卡片被挡住了一部分，先把它的价格和购买按钮滚进画面。
                self.swipe(900, 775, 900, 775 - min(475, title.y - 260))
                continue
            self.swipe(900, 775, 900, 300)
        title = find_text(card_hits, "零时馈礼")
        if title is None or title.y > 380:
            raise SkipTask("未找到零时馈礼")
        card_x = title.x
        card = [hit for hit in card_hits if abs(hit.x - card_x) < 250 and title.y <= hit.y < title.y + 440]
        price = next((hit for hit in card if re.fullmatch(r"[×xX*]\s*0", hit.text.strip())), None)
        buy = find_text(card, "购买")
        if price is None or buy is None:
            raise SkipTask("零时馈礼价格不是 0，或已售完")
        self.log("已确认零时馈礼价格为 0")
        self.tap(*center(buy))
        confirmation = self._hits((230, 180, 1500, 820))
        dialog = [hit for hit in confirmation if 500 <= hit.x <= 1080 and 230 <= hit.y <= 630]
        if not find_text(dialog, "零时馈礼"):
            raise RuntimeError("购买确认框不是零时馈礼，未确认")
        # 确认框通常不显示价格行，价格留在后面的卡片上。两处一起读：
        # 要么确认框里明确写着零价，要么卡片价格仍是零且没有变化。
        words = [re.sub(r"\s+", "", hit.text) for hit in dialog]
        zero_price = re.compile(
            r"(?:免费|免费购买|[×xX*]0|(?:价格|售价|消耗|花费|总价)[:：]?(?:水晶|钻石)?[×xX*]?0(?:水晶|钻石)?"
            r"|(?:购买|确认购买)[（(]?[×xX*]0[）)]?)")
        price_clue = re.compile(r"\d|付费|收费|支付|充值|免费|价格|售价|总价|消耗|花费|水晶|钻石|人民币|元|[￥¥]")
        price_labels = [word for word in words if price_clue.search(word)]
        cancel = [hit for hit, word in zip(dialog, words)
                  if word == "取消" and 850 < hit.x < 1040 and 530 < hit.y < 610]
        if not ("是否购买零时馈礼" in words and "购买" in words and len(cancel) == 1):
            raise RuntimeError("无法确认零时馈礼的提示和按钮，未提交购买")
        if price_labels and not all(zero_price.fullmatch(word) for word in price_labels):
            raise RuntimeError("无法确认零时馈礼最终价格为零，未提交购买")
        card_zero = any(abs(hit.x - card_x) < 250 and 600 <= hit.y <= 740
                        and re.fullmatch(r"[×xX*]\s*0", hit.text.strip()) for hit in confirmation)
        card_buy = any(abs(hit.x - card_x) < 250 and 620 <= hit.y <= 760 and hit.text.strip() == "购买"
                       for hit in confirmation)
        if not price_labels and not (card_zero and card_buy):
            # 两处都没读到价格：取消这次购买，确认回到商品列表后按跳过处理。
            price_dialog = self.runner.last_decision_frame
            self.tap(*center(cancel[0]), 0.9)
            for _ in range(3):
                shop = self._hits()
                item = any(hit.text == "零时馈礼" and abs(hit.x - title.x) < 60 and abs(hit.y - title.y) < 60 for hit in shop)
                if item and find_text(shop, "吼美礼包") and not find_text(shop, "是否购买") and not find_text(shop, "取消"):
                    raise SkipTask("零时馈礼确认框和卡片都没有读到免费价格，已取消购买", decision_frame=price_dialog)
                self.sleep(0.4)
            raise RuntimeError("零时馈礼未提交购买，取消后未确认已返回商品列表")
        candidates = [hit for hit, word in zip(dialog, words) if hit.y > 490 and re.fullmatch(
            r"(?:购买|确认购买)(?:[（(]?[×xX*]0[）)]?)?|免费购买", word)]
        if len(candidates) != 1:
            raise RuntimeError("未确认唯一的零时馈礼购买按钮")
        self.tap(*center(candidates[0]), 0.9)
        if not self._text("购买成功", (490, 220, 1110, 650)):
            raise RuntimeError("未看到零时馈礼购买成功提示")
        self.tap(800, 555)

    # ---- 战斗：快捷 ----

    def _rift(self) -> None:
        """打开活动页里的多元裂缝。"""
        self._battle_picker()
        self._click("活动", (35, 175, 185, 490))
        # 列表会保留上次的滚动位置：先向上找，再向下按重叠步长扫一遍，保证不漏。
        for start, end in ((350, 650), (740, 440)):
            previous = None
            for attempt in range(9):
                shot = self._screen()
                if self._dismiss_closed_activity(self._hits(frame=shot)):
                    previous = None
                    continue
                hits = self._region(shot, (925, 180, 1535, 875), 0.65)
                hit = find_text(hits, "多元裂缝")
                if hit:
                    if hit.y < 210:
                        self.swipe(1290, 350, 1290, 650, 650, 0.8)
                        continue
                    self.tap(*center(hit), 1.0)
                    for _ in range(6):
                        shot = self._screen()
                        if self._dismiss_closed_activity(self._hits(frame=shot)):
                            raise SkipTask("多元裂缝当前不在活动时间内")
                        stages = self._region(shot, (550, 150, 1535, 740), 0.65)
                        if all(find_text(stages, name) is not None for name in ("使魔的爱", "虚轴之庭")):
                            return
                        self.sleep(0.6)
                    raise RuntimeError("点击多元裂缝后未确认关卡地图，已停止导航")
                visible = [h for h in hits if not any(label in h.text for label in ("重置时间", "剩余时间", "展示时间"))]
                unchanged = (previous and visible and len(previous) == len(visible)
                             and all(a.text == b.text and abs(a.y - b.y) < 12 for a, b in zip(previous, visible)))
                if unchanged or attempt == 8:
                    break
                previous = visible
                self.swipe(1290, start, 1290, end, 650, 0.8)
        raise RuntimeError("活动列表双向查找后仍未找到多元裂缝，请确认入口是否开放")

    def _open_quick_detail(self, stage: str) -> None:
        self._rift()
        if stage == "使魔的爱":
            hit = self._text(stage, (570, 160, 990, 740))
            if hit is None:
                raise RuntimeError("多元裂缝未找到使魔的爱入口")
            # 文字在可点击的关卡图标上方。
            self.tap(hit.x + hit.width // 2, hit.y + hit.height + 75, 1.2)
            return
        self._click(stage, (570, 160, 1520, 740))
        for _ in range(6):
            hits = self._hits()
            header = [h for h in hits if 1290 <= h.x <= 1580 and 150 <= h.y <= 240]
            launch = [h for h in hits if 770 <= h.x <= 965 and 575 <= h.y <= 735]
            # 蓝色三角可能被读成一个标签，也可能被拆成上下两个字。
            has_launch = find_text(launch, "出击") or all(
                any(hit.text.strip() == character for hit in launch) for character in ("出", "击"))
            if find_text(header, stage) and has_launch:
                self.tap(850, 660)
                return
            self.sleep(0.6)
        raise RuntimeError("未确认虚轴之庭地图，未点击出击")

    def _quick_allowance(self, stage: str, *, allow_zero: bool = False) -> int:
        label = "今日剩余次数" if stage == "使魔的爱" else "今日免费"
        for _ in range(8):
            hits = self._hits((735, 145, 1450, 850))
            if stage == "使魔的爱":
                detail = any(stage in hit.text and hit.y < 230 for hit in hits)
            else:
                # 虚轴之庭的详情页标题是轮换的角色名而不是地图名，改用详情控件和进度标签确认。
                detail = all(find_text(hits, text) is not None for text in ("进度", "已参与次数", "选择助战好友", "快捷战斗"))
            remaining = integer_after(hits, label) if detail else None
            if stage == "虚轴之庭" and remaining is None and self._axis_exhausted(hits):
                # 最后一场免费打完后，游戏会去掉免费次数和快捷战斗按钮，改成 35 体力的付费重打。绝不进入。
                remaining = 0
            if remaining is not None:
                if remaining == 0 and not allow_zero:
                    raise SkipTask(f"{stage}{'今日次数' if stage == '使魔的爱' else '今日免费次数'}已用完")
                self.log(f"{stage}可用次数 {remaining}")
                return remaining
            self.sleep(0.6)
        raise RuntimeError(f"未确认{stage}详情页或无法识别{label}，未执行快捷战斗")

    @staticmethod
    def _axis_exhausted(hits: list[Hit]) -> bool:
        participation = find_text(hits, "已参与次数")
        counts = re.fullmatch(r"已参与次数\s*[:：]?\s*(\d+)\s*/\s*(\d+)", participation.text.strip()) if participation else None
        return (find_text(hits, "进度") is not None and find_text(hits, "选择助战好友") is not None
                and integer_after(hits, "消耗体力") == 35 and counts is not None and int(counts[1]) == int(counts[2]) > 0
                and find_text(hits, "今日免费") is None and find_text(hits, "快捷战斗") is None)

    def quick_battle(self, options: dict) -> dict:
        stage = str(options.get("stage", "使魔的爱"))
        if stage not in ("使魔的爱", "虚轴之庭"):
            raise ValueError("快捷战斗 stage 仅支持使魔的爱或虚轴之庭")
        operations = battles = 0
        self._open_quick_detail(stage)
        allowance = self._quick_allowance(stage)
        for _ in range(12):
            count = self._execute_quick(stage, allowance)
            self._open_quick_detail(stage)
            remaining = self._quick_allowance(stage, allow_zero=True)
            if remaining != allowance - count:
                raise RuntimeError("免费次数未按确认的战斗次数减少，已停止后续快捷战斗")
            operations += 1
            battles += count
            progress = {"operations": operations, "battles": battles, "remaining_free": remaining}
            self.runner.details["quick_battle"] = progress
            if stage == "使魔的爱" or remaining == 0:
                return progress
            allowance = remaining
        raise RuntimeError("虚轴之庭快捷战斗超过安全上限，已停止")

    def _execute_quick(self, stage: str, allowance: int) -> int:
        """在详情页提交一次快捷战斗并确认结算，返回本次场数。每一帧都重新核对全部数值。"""
        self._click("快捷战斗", (1040, 740, 1440, 870))
        expected = None
        missing = 0
        while missing < 4:
            dialog = self._hits((600, 300, 1010, 640))
            if not find_text(dialog, "快速战斗") and not find_text(dialog, "快捷战斗"):
                raise RuntimeError("无法核对快捷战斗确认框")
            counts = [int(hit.text) for hit in dialog if 465 <= hit.y <= 515 and 670 <= hit.x <= 810
                      and re.fullmatch(r"\d{1,2}", hit.text)]
            if len(counts) != 1 or not 1 <= counts[0] <= 3:
                raise RuntimeError("无法识别快捷战斗场数，未确认")
            count = counts[0]
            if expected is not None and count != expected:
                raise RuntimeError("快捷战斗场数调整未生效，未确认")
            if count > allowance:
                if count == 1:
                    raise RuntimeError("快捷战斗次数超出免费次数，未确认")
                expected = count - 1
                self.tap(641, 492)
                continue
            values = [int(hit.text) for hit in sorted(dialog, key=lambda hit: hit.x)
                      if 385 <= hit.y <= 455 and re.fullmatch(r"\d{1,4}", hit.text)]
            if len(values) != 2:
                raise RuntimeError("无法确认快捷战斗体力变化，未确认")
            cost = count * 30 if stage == "使魔的爱" else 0
            if values[0] < cost or values[0] - values[1] != cost:
                raise RuntimeError("快捷战斗体力消耗与预期不符，未确认")
            buttons = [hit for hit in dialog if hit.text.strip() == "确定" and 600 <= hit.x < 800 and 535 <= hit.y < 640]
            if len(buttons) > 1:
                raise RuntimeError("快捷战斗确认按钮不唯一，未确认")
            if buttons:
                self.tap(*center(buttons[0]))
                break
            expected = count
            missing += 1
            self.sleep(0.6)
        else:
            raise RuntimeError("未找到快捷战斗确认按钮，未确认")
        for _ in range(12):
            self.sleep(0.6)
            # 结算标题和确认按钮要在同一整帧上识别；只裁按钮区域可能读不到文字。
            hits = self._hits()
            confirm = self._result_button(hits)
            if confirm:
                self.tap(*center(confirm))
                for _ in range(8):
                    current = self._hits()
                    if (not find_text(current, "战斗结算")
                            and (self._combat_map(current) or find_text(current, "选择助战好友")
                                 or (find_text(current, "使魔的爱") and find_text(current, "虚轴之庭")))):
                        return count
                    self.sleep(0.5)
                raise RuntimeError("快捷结算已确认一次，但未确认已离开结算页")
        raise RuntimeError("快捷战斗后未识别到结算")

    # ---- 战斗：体力本 ----

    def _activity(self) -> None:
        """打开难度 B 且仍在开放期内的日常活动关卡地图。"""
        self._battle_picker(require_bonus_stamina=True)
        self._click("活动", (35, 175, 185, 490))
        # 活动图案随版本变化，用难度 B 标签及其附近的剩余时间标签识别。只有右列会滚动，并保留上次的位置。
        midpoint = 800

        def priority(tag: Hit) -> tuple[int, int]:
            return (0, 0) if tag.x < midpoint else (1, tag.y)

        excluded = set()
        for start, end in ((350, 650), (740, 440)):
            previous = None
            for attempt in range(9):
                hits = self._hits((180, 160, 1550, 875))
                difficulty = [h for h in hits if re.search(r"难度指数\s*[:：]?\s*B\b", h.text, re.I) and 190 <= h.y <= 700]
                timers = [h for h in hits if "剩余时间" in h.text
                          and any(int(value) > 0 for value in re.findall(r"\d+", h.text.split("剩余时间", 1)[1]))]
                signature = tuple(sorted((h.text, round(h.y / 30)) for h in hits if h.x >= 925
                                         and not any(word in h.text for word in ("剩余时间", "重置时间", "展示时间"))))
                reopened = False
                for tag in sorted(difficulty, key=priority):
                    key = (signature, round(tag.x / 30), round(tag.y / 30))
                    if key in excluded:
                        continue
                    same_column = lambda h: (h.x >= midpoint) == (tag.x >= midpoint)
                    # 空想迷域也带 B 标签，但它不是日常体力本。
                    if any("空想迷域" in h.text and same_column(h) and -80 <= h.y - tag.y < 180 for h in hits):
                        continue
                    if any(same_column(timer) and abs(tag.x - timer.x) < 340 and abs(tag.y - timer.y) < 65 for timer in timers):
                        self.tap(max(300, tag.x - 190), tag.y + 115, 1.0)
                        attempts, card = 0, {}
                        while attempts < 6:
                            shot = self._screen()
                            full = self._hits(frame=shot)
                            if self._tabs_visible([h for h in full if h.x < 185 and 175 <= h.y < 490]):
                                self.sleep(0.6)
                                attempts += 1
                                continue
                            if find_text(full, "空想迷域"):
                                excluded.add(key)
                                self._battle_picker()
                                self._click("活动", (35, 175, 185, 490))
                                reopened = True
                                break
                            if any(re.fullmatch(r"(?:\d+-\d+|BONUS)", h.text.strip(), re.I) for h in stage_labels(shot, complete=True)):
                                return
                            if self._title_card(full):
                                # 进入地图后的章节过场：先只显示章节名，关卡图标要等它结束才出现。
                                self._hold_title_card(card)
                                continue
                            self.sleep(0.6)
                            attempts += 1
                        if reopened:
                            break
                        # 失败截图取的是最后一个决策帧；回首页以后留下的是首页画面，换回最后一帧地图。
                        last = self.runner.last_decision_frame
                        self._home()
                        self.runner.last_decision_frame = last
                        raise RuntimeError("点击活动后未确认日常关卡地图，已返回首页")
                if reopened:
                    previous = None
                    continue
                if signature and signature == previous:
                    break
                previous = signature
                if attempt < 8:
                    self.swipe(1290, start, 1290, end, 650, 0.8)
        raise SkipTask("未找到难度 B 且仍有剩余时间的活动")

    @staticmethod
    def _title_card(hits: list[Hit]) -> bool:
        """关卡地图的章节过场：章节名显示在画面正中，和右上角的章节入口同名。"""
        corner = {re.sub(r"\s+", "", hit.text) for hit in hits if hit.x >= 1100 and 150 <= hit.y < 240}
        return any(len(name) >= 2 and name in corner for name in (
            re.sub(r"\s+", "", hit.text) for hit in hits
            if 350 <= hit.x + hit.width // 2 <= 1250 and 400 <= hit.y < 620))

    def _hold_title_card(self, state: dict) -> None:
        """章节过场中的一帧：只等待，不占尝试次数。state 记着这一段过场的开始时刻和是否已经点过。
        过了 TITLE_CARD_TAP_AFTER 还没结束就点一次地图空白处；等满 TITLE_CARD_WAIT 仍未结束则停下。"""
        now = time.monotonic()
        started = state.setdefault("since", now)
        if now - started >= TITLE_CARD_WAIT:
            raise RuntimeError("关卡地图的章节过场迟迟不结束，关卡图标没有出现")
        if now - started >= TITLE_CARD_TAP_AFTER and not state.get("tapped"):
            state["tapped"] = True
            self.log("关卡地图的章节过场未结束，点击地图空白处")
            self.tap(*TITLE_CARD_TAP_POINT)
        else:
            self.sleep(1.0)

    def _stage(self, name: str) -> None:
        """在关卡地图上打开指定关卡（如 1-1 或 BONUS）的详情。"""
        attempts, card = 0, {}
        while attempts < 6:
            shot = self._screen()
            hit = next((h for h in stage_labels(shot, name) if re.sub(r"\s+", "", h.text).upper() == name.upper()), None)
            if hit:
                # 关卡名印在关卡图标正上方。
                self.tap(hit.x + hit.width // 2, hit.y + 110, 1.2)
                if self._stage_detail_visible(name):
                    return
                self.sleep(0.8)
                attempts += 1
                card.clear()
                continue
            full = self._hits(frame=shot)
            # 翻页后的章节过场：地图变暗、只在正中显示章节名，关卡图标要等它结束才出现。
            # 关卡图标还看得见的页面不当作过场，否则停在别的页时会一直等下去。
            if self._title_card(full) and not any(
                    STAGE_LABEL.fullmatch(re.sub(r"\s+", "", h.text)) for h in stage_labels(shot, complete=True)):
                self._hold_title_card(card)
                continue
            page = map_page(shot, full)
            if page:
                current, total = page
                number = re.fullmatch(r"(\d+)-\d+", name)
                target = total if name == "BONUS" else int(number[1]) if number else 1
                if not 1 <= target <= total:
                    raise RuntimeError(f"关卡 {name} 所在页超出当前地图范围")
                if current != target:
                    # 翻页之后可能是一段章节过场，重新计时。
                    self.tap(928 if current < target else 674, 828, 1.2)
                    attempts += 1
                    card.clear()
                    continue
            self.sleep(0.6)
            attempts += 1
        raise RuntimeError(f"关卡地图未找到 {name}")

    @staticmethod
    def _matches_title(detail: list[Hit], name: str) -> bool:
        titles = {stage for hit in detail for stage in re.findall(
            r"(?<![A-Z0-9-])(?:\d+-\d+|BONUS)(?![A-Z0-9-])", re.sub(r"\s+", "", hit.text).upper())}
        return titles == {name.upper()}

    def _stage_detail_visible(self, name: str) -> bool:
        detail = self._hits((735, 145, 1040, 265))
        return self._matches_title(detail, name) and find_text(detail, "最高得分") is not None

    def _first_clear_stage(self, name: str, options: dict) -> None:
        """最高得分为 0 的关卡先打通一次。"""
        self._stage(name)
        score = None
        for _ in range(5):
            detail = self._hits((745, 145, 1030, 265))
            if self._matches_title(detail, name):
                score = integer_after(detail, "最高得分")
                if score is not None:
                    break
            self.sleep(0.5)
        if score is None:
            raise RuntimeError(f"无法识别 {name} 最高得分，未判断是否需首通")
        self.log(f"{name} 最高得分 {score}，{'开始首通' if score == 0 else '已通关'}")
        if score == 0:
            self._start_stage(name, options)
        else:
            self.tap(70, 168, 1.2)

    def _optional_stage_visible(self, name: str) -> bool:
        """第二页是否出现了 name。结算后新图标和它的橙色标题是分别淡入的，先等解锁动画结束。"""
        self.sleep(2.0)
        missing = 0
        for _ in range(5):
            shot = self._screen()
            labels = {re.sub(r"\s+", "", h.text).upper() for h in stage_labels(shot, name)}
            page = map_page(shot)
            on_page_two = page is not None and page[0] == 2 and 2 <= page[1] <= 6
            if on_page_two and any(label == "BONUS" or re.fullmatch(r"2-\d+", label) for label in labels):
                if name.upper() in labels:
                    self.log(f"第二页已出现 {name}，继续检查首通")
                    return True
                missing += 1
                if missing >= 2:
                    self.log(f"已重复检查第二页，当前未出现 {name}")
                    return False
            else:
                missing = 0
            self.sleep(0.8)
        raise RuntimeError(f"未确认第二页地图，无法判断是否出现 {name}")

    def _stamina(self) -> int:
        return self._confirmed_stamina(doubled=False)

    def _confirmed_stamina(self, *, doubled: bool) -> int:
        """连续两帧读到同一个数值才采信；切换显示的途中可能只读得到“270”里的“70”。"""
        previous = None
        ordinary_only = doubled
        parse = double_stamina if doubled else stamina
        label = "双倍体力" if doubled else "普通体力"
        for _ in range(20):
            hits = read_stamina_hud(self._screen())
            value = parse(hits)
            if value is not None and value == previous:
                self.log(f"{label}复核：{value}（连续两帧一致；OCR：{' / '.join(h.text for h in hits)}）")
                return value
            previous = value
            ordinary_only = ordinary_only and stamina(hits) is not None
            self.sleep(0.4)
        if ordinary_only:
            raise SkipTask("顶部持续只显示普通体力，已跳过额外 BONUS")
        raise RuntimeError(f"无法连续确认{label}，未使用本次识别结果（顶部可能正在切换显示）")

    def _exchange_snapshot(self) -> tuple[list[Hit], bool]:
        """读体力兑换弹窗，返回 (识别结果, 是否出现付费字样或钻石图标)。"""
        shot = self._screen()
        hits = read_text(shot, (300 / 1600, 220 / 900, 1300 / 1600, 730 / 900))
        premium = bool(re.search(r"钻石|水晶|充值|人民币|￥|¥", "".join(h.text for h in hits)))
        return hits, premium or self._asset(shot, "premium_diamond.png", (0.25, 0.25, 0.8, 0.75), 0.92) is not None

    def _cancel_exchange(self, hits: list[Hit], reason: str) -> None:
        """关掉体力兑换弹窗，不确认任何购买。"""
        for _ in range(3):
            cancel = next((h for h in hits if h.text.strip() == "取消" and 800 <= h.x <= 1200 and 500 <= h.y <= 700), None)
            if cancel is not None:
                self.tap(*center(cancel), 1.0)
            else:
                # 安卓返回键能关掉未知的弹窗，而且不会同意购买。
                self._after_scroll = None
                self.runner.key(4, 1.0)
            self.log(f"已取消体力兑换：{reason}")
            hits, premium = self._exchange_snapshot()
            if not premium and not any(h.text.strip() == "取消" for h in hits):
                return
            reason = "继续关闭后续体力兑换弹窗"
        raise RuntimeError("体力兑换弹窗未关闭，未确认任何购买")

    @staticmethod
    def _combat_hud(hits: list[Hit]) -> bool:
        hud = [hit for hit in hits if hit.x < 570 and hit.y < 55]
        if any(hit.x < 90 and re.fullmatch(r"HP\s*[:：]?\s*\d+\s*/\s*\d+", hit.text.strip(), re.I) for hit in hud):
            return True
        label = any(hit.x < 90 and hit.text.strip().upper() == "HP" for hit in hud)
        # 斜杠有时读不出来：8858/8858 会读成 885878858。HP 右边的长串数字同样算血量读数。
        value = any(hit.x >= 80 and re.fullmatch(r"\d+\s*/\s*\d+|\d{6,}", hit.text.strip()) for hit in hud)
        return label and value

    @staticmethod
    def _combat_map(hits: list[Hit]) -> bool:
        """是否回到了关卡地图（顶部菜单或底部页码加战况/兑换）。"""
        top = [hit for hit in hits if 70 <= hit.y < 130]
        footer = [hit for hit in hits if hit.y >= 775]
        page = any(740 <= hit.x < 850 and re.fullmatch(r"\d+\s*/\s*\d+", hit.text.strip()) for hit in footer)
        return bool((find_text(top, "首页") and find_text(top, "战斗"))
                    or (page and find_text(footer, "战况") and find_text(footer, "兑换")))

    def _check_combat_foreground(self, serial: str) -> None:
        if self.device.serial != serial:
            raise RuntimeError("ADB 设备地址已变化，已停止战斗输入")
        if self.device.foreground_package() != self.device.package:
            raise RuntimeError("游戏已离开前台或前台状态不明，已停止战斗输入，请重新启动游戏")

    @staticmethod
    def _blocking_dialog(hits: list[Hit]) -> bool:
        center_words = "".join(h.text for h in hits if 320 <= h.x <= 1250 and 140 <= h.y <= 785)
        return any(word in center_words for word in (
            "网络连接中断", "重新连接", "网络异常", "连接超时", "游戏暂停", "继续游戏", "退出战斗", "重新登录", "网络正在重连"))

    def _interrupted_frame(self, serial: str) -> list[Hit] | None:
        """两个战斗输入之间再看一眼画面；战斗已经结束或被打断时返回这一帧。"""
        self._check_combat_foreground(serial)
        hits = self._hits(recover_transport=False)
        if (self._blocking_dialog(hits) or not self._combat_hud(hits)
                or find_text(hits, "战斗结算") or find_text(hits, "失败")):
            return hits
        return None

    def _combat(self, options: dict) -> None:
        """打完一场：按配置发送战斗输入，直到确认结算并回到关卡地图。"""
        combat = options.get("combat", {})
        weapons = list(weapon_plan(combat).items())
        max_cycles = int(combat.get("max_cycles", 24))
        movement_ms = int(combat.get("movement_ms", 6500))
        hold_ms = int(combat.get("hold_ms", 900))
        move = combat.get("mode", "move_shoot") == "move_shoot"
        self.log("战斗按键：" + "，".join(f"{slot}={weapon.get('mode', 'off')}" for slot, weapon in weapons))
        serial = self.device.serial
        cycle = reconnects = 0
        hud_checks, map_frames, settlement_checks = 8, 0, 0
        once_sent: set[str] = set()
        settlement_seen = confirmation_sent = False
        pending = None
        while True:
            self.runner._check_cancel()
            try:
                self._check_combat_foreground(serial)
                hits = pending if pending is not None else self._hits(recover_transport=False)
                pending = None
                if self._blocking_dialog(hits):
                    raise NavigationError("战斗中出现暂停或连接提示，已停止输入")
                if not settlement_seen and find_text(hits, "失败"):
                    raise RuntimeError("体力本战斗失败")
                showing_result = find_text(hits, "战斗结算") is not None
                if settlement_seen or showing_result:
                    settlement_seen = True
                    settlement_checks += 1
                    if confirmation_sent:
                        button_left = any(700 <= h.x <= 1170 and 700 <= h.y <= 825
                                          and h.text.strip() in ("确定", "再次挑战") for h in hits)
                        if not showing_result and not button_left and self._combat_map(hits):
                            map_frames += 1
                            if map_frames == 2:
                                self.log("已确认战斗结算，返回关卡地图")
                                return
                        else:
                            map_frames = 0
                    else:
                        confirm = self._result_button(hits)
                        if confirm:
                            self._check_combat_foreground(serial)
                            # 传输错误可能发生在点击已经送达之后，所以只点一次。
                            confirmation_sent = True
                            settlement_checks = 0
                            self.tap(*center(confirm), 1.0)
                    if settlement_checks >= 8:
                        if confirmation_sent:
                            raise RuntimeError("结算确认已发送，但未确认返回关卡地图")
                        raise RuntimeError("已发现战斗结算，但未完整确认结算按钮")
                    self.sleep(0.6)
                    continue
                if not self._combat_hud(hits):
                    hud_checks -= 1
                    if not hud_checks:
                        raise RuntimeError("未确认战斗画面，已停止战斗输入")
                    self.sleep(0.6)
                    continue
                if cycle == 0:
                    self.log("已确认战斗画面，开始当前战斗输入")
                hud_checks = 4
                if cycle >= max_cycles:
                    raise RuntimeError("体力本战斗超时，已停止后续刷取")
                self._check_combat_foreground(serial)
                cycle += 1
                sent = False
                for slot, weapon in weapons:
                    mode = weapon.get("mode", "off")
                    if mode == "off" or (mode == "once" and slot in once_sent):
                        continue
                    if sent:
                        pending = self._interrupted_frame(serial)
                        if pending is not None:
                            break
                    if mode in ("tap", "once"):
                        if mode == "once":
                            once_sent.add(slot)
                        self.tap(int(weapon["x"]), int(weapon["y"]), 0.1)
                        self.log(f"战斗循环 {cycle}/{max_cycles}：{slot} 点按已发送（{mode}）")
                    elif mode == "hold":
                        self.swipe(int(weapon["x"]), int(weapon["y"]), int(weapon["x"]), int(weapon["y"]), hold_ms, 0.1)
                        self.log(f"战斗循环 {cycle}/{max_cycles}：{slot} 长按 {hold_ms} 毫秒已发送")
                    sent = True
                if pending is not None:
                    continue
                if move:
                    if sent:
                        pending = self._interrupted_frame(serial)
                        if pending is not None:
                            continue
                    self.swipe(210, 690, 345, 690, movement_ms, 0.5)
                else:
                    self.sleep(movement_ms / 1000)
            except AdbTransportError as error:
                while reconnects < 2:
                    reconnects += 1
                    self.log(f"战斗中 ADB 连接中断，尝试重新连接（{reconnects}/2）：{error}")
                    self.sleep(1.5)
                    try:
                        self.device.connect(rediscover=False)
                    except AdbError as failure:
                        error = failure
                    else:
                        break
                else:
                    raise RuntimeError("战斗中 ADB 连接中断，已用完两次重连机会") from error
                hud_checks, map_frames = 4, 0

    def _bonus_stamina(self) -> int:
        balance = self._stamina()
        if balance < 50:
            raise StaminaTooLow(balance)
        return balance

    def _bonus_cost(self) -> int:
        cost = integer_after(self._hits((760, 635, 1415, 730)), "消耗体力")
        if cost not in (50, 100):
            raise RuntimeError("无法确认 BONUS 详情页消耗为 50 或 100，未开战")
        return cost

    def _prepare_bonus(self) -> None:
        """按当前普通体力决定是否开双倍券：100 点起用券，50–99 点普通刷取。"""
        balance = self._bonus_stamina()
        for _ in range(3):
            expected = 100 if balance >= 100 else 50
            if self._bonus_cost() != expected:
                self.tap(1375, 680)
            # 即使开关已经正确，也用新画面重新读体力和价格；不因为界面没有回应就反复切换。
            balance = self._bonus_stamina()
            if self._bonus_cost() != expected:
                raise RuntimeError("双倍券开关与详情页消耗无法确认，未开战")
            if (balance >= 100) == (expected == 100):
                self.log(f"BONUS 开战核对：普通体力 {balance}，双倍券{'开启' if expected == 100 else '关闭'}，详情页消耗 {expected}")
                return
        raise RuntimeError("普通体力在用券阈值附近反复变化，未开战")

    def _start_stage(self, name: str, options: dict, *, extra_bonus: bool = False) -> None:
        """在关卡详情页开战并打完。开战前再核对一次体力。"""
        if name == "BONUS":
            if extra_bonus and self._confirmed_stamina(doubled=True) < 50:
                raise SkipTask("当前双倍体力不足 50，已跳过额外 BONUS")
            self._prepare_bonus()
        else:
            detail_cost = integer_after(self._hits((760, 635, 1050, 730)), "消耗体力")
            if detail_cost is None or detail_cost < 0:
                raise RuntimeError(f"无法识别 {name} 消耗体力")
            if self._stamina() < detail_cost:
                raise SkipTask(f"体力不足以挑战 {name}")
        self._click("选择助战好友", (725, 745, 1090, 865))
        self.tap(530, 325)
        self._click("开战", (820, 765, 1240, 885))
        self.sleep(float(options.get("load_wait", LOAD_WAIT)))
        self._combat(options)

    def _run_stage(self, name: str, options: dict, *, extra_bonus: bool = False) -> None:
        self._stage(name)
        self._start_stage(name, options, extra_bonus=extra_bonus)

    def bonus_double_stamina(self, options: dict) -> dict:
        self._home()
        self._bonus_stamina()
        balance = self._confirmed_stamina(doubled=True)
        if balance < 50:
            raise SkipTask(f"当前双倍体力 {balance} 不足 50，已跳过额外 BONUS")
        self._activity()
        self.log(f"当前双倍体力 {balance}，准备额外一次 BONUS")
        self._run_stage("BONUS", options, extra_bonus=True)
        self.runner.details["bonus_double_stamina"] = {"runs": 1, "initial_double_stamina": balance, "max_runs": 1}
        try:
            final_stamina = self._stamina()
        except RuntimeError as exc:
            # 战斗已经在地图上结算完；余额读不到，不该把这一轮变成可重试的失败。
            final_stamina = None
            self.log(f"额外 BONUS 已完成，结算后余额读取失败：{exc}")
        return {"runs": 1, "stop_reason": "daily_extra_completed", "initial_double_stamina": balance,
                "final_stamina": final_stamina, "max_runs": 1}

    def stamina_farm(self, options: dict) -> dict:
        self._activity()
        # 用关卡显示的最高得分判断是否首通；读不到得分时不进入未知关卡。
        if options.get("first_clear", "auto") in (True, "auto"):
            self._bonus_stamina()
            for name in ("1-1", "1-2", "1-3", "2-1"):
                self._first_clear_stage(name, options)
            # 下一关可能要到 2-1 通关后才出现，所以通关后重新看地图，不缓存最初的关卡列表。
            for number in range(2, 9):
                name = f"2-{number}"
                if not self._optional_stage_visible(name):
                    break
                self._first_clear_stage(name, options)
            else:
                raise RuntimeError("第二页首通检查达到安全上限，未开始 BONUS")
        runs = 0
        limit = int(options.get("max_runs", 20))
        while limit == 0 or runs < limit:
            try:
                self._bonus_stamina()
                self._run_stage("BONUS", options)
            except StaminaTooLow as exc:
                if runs == 0:
                    raise
                self.log(f"BONUS 已完成 {runs} 次；{exc}")
                return {"runs": runs, "stop_reason": "stamina_below_minimum", "final_stamina": exc.balance,
                        "max_runs": limit, "min_stamina": 50}
            runs += 1
            self.runner.details["stamina_farm"] = {"runs": runs, "max_runs": limit, "min_stamina": 50}
            self.log(f"第 {runs} 次 BONUS 已完成，继续检查普通体力")
        self.log(f"BONUS 已达到本次上限 {limit} 次")
        return {"runs": runs, "stop_reason": "max_runs_reached", "max_runs": limit, "min_stamina": 50}

    # ---- 使魔探险 ----

    @staticmethod
    def _expedition_count(hits: list[Hit]) -> tuple[int, int] | None:
        """读左上角的“已接取的探险数 n/m”；读不出完整的比例时返回 None。"""
        header = sorted((h for h in hits if 260 <= h.x < 650 and 150 <= h.y < 215), key=lambda h: h.x)
        match = re.fullmatch(r"[·•●・]*已接[取收]的探险数[:：]?(\d{1,2})[/／](\d{1,2})",
                             re.sub(r"\s+", "", "".join(h.text for h in header)))
        if match:
            current, limit = map(int, match.groups())
            if 0 <= current <= limit and limit > 0:
                return current, limit
        return None

    def _dispatch_count(self, shot: bytes, page: list[Hit]) -> tuple[int, int] | None:
        if self._blocking_dialog(page):
            return None
        count = self._expedition_count(page)
        if count is None and (find_text(page, "探险数") or find_text(page, "使魔探险将于")):
            count = self._expedition_count(self._region(shot, (260, 156, 680, 233), 0.75))
        return count

    def _expedition_page(self) -> tuple[Frame, list[Hit]]:
        # 滚动检查在滑动之后已经截过这一屏：直接复用，任何输入都会让缓存的帧作废。
        shot, self._after_scroll = self._after_scroll, None
        if shot is None:
            shot = self._screen()
        page = self._hits(frame=shot)
        if self._blocking_dialog(page) or (
                self._expedition_count(page) is None and not find_text(page, "使魔探险将于")):
            raise NavigationError("未确认使魔探险列表，已停止滚动和派遣")
        return shot, page

    def _scroll_expeditions(self, shot: Frame, *, to_top: bool = False) -> bool:
        """滚动探险列表，返回画面是否有变化。"""
        box = (1080, 270, 1500, 850)
        before = shot.image.crop(box)
        start, end = (300, 790) if to_top else (770, 285)
        self.swipe(1210, start, 1210, end)
        self._after_scroll = self._screen()
        return max(ImageStat.Stat(ImageChops.difference(before, self._after_scroll.image.crop(box))).mean) >= 2

    def _rewind_expeditions(self) -> None:
        for _ in range(60):
            shot, _ = self._expedition_page()
            if not self._scroll_expeditions(shot, to_top=True):
                return
        raise RuntimeError("使魔探险列表未确认已返回顶部")

    def _find_dispatched(self, target: Card, before: tuple[int, int], evidence: dict, started: float) -> bool:
        """出发后计数没有变化时，在整个列表里找目标任务，用它的倒计时核实这次派遣。"""
        self._rewind_expeditions()
        at_bottom = False
        for _ in range(60):
            shot, page = self._expedition_page()
            count = self._dispatch_count(shot, page)
            if count is None:
                return False
            evidence["after"] = f"{count[0]}/{count[1]}"
            if count == (before[0] + 1, before[1]):
                evidence["verification"] = "count_increased"
                return True
            if count != before:
                return False
            cards = parse_cards(page)
            match = freshly_running(cards, target, time.monotonic() - started)
            if match:
                evidence.update(verification="target_timer", remaining_seconds=match.remaining)
                self.log(f"已在「{target.name}」卡片核实派遣后的剩余时间")
                return True
            if at_bottom or any(card.name == target.name and card.state == "selectable" for card in cards):
                return False
            at_bottom = not self._scroll_expeditions(shot)
        return False

    def expeditions(self, options: dict) -> dict:
        self._tasks("使魔探险")
        for _ in range(4):
            hits = self._hits()
            if self._expedition_count(hits) is not None or find_text(hits, "使魔探险将于"):
                break
            self.sleep(0.6)
        else:
            raise RuntimeError("未确认已进入使魔探险页面")
        progress = {"claimed": 0, "dispatched": 0}
        self.runner.details["expeditions"] = progress
        stationary = 0
        for _ in range(60):
            shot, page = self._expedition_page()
            reward = find_text(self._region(shot, (1130, 250, 1480, 870), 0.75), "点击领取奖励")
            if reward:
                accepted = self._expedition_count(page)
                self.tap(*center(reward), 0.6)
                for _ in range(5):
                    after = self._hits()
                    if find_text(after, "获得奖励"):
                        self.tap(800, 740)
                        break
                    left = self._expedition_count(after)
                    if accepted is not None and left is not None and left[1] == accepted[1] and left[0] < accepted[0]:
                        break
                    self.sleep(0.4)
                else:
                    raise RuntimeError("未确认使魔探险奖励领取成功")
                progress["claimed"] += 1
                stationary = 0
                continue
            stationary = 0 if self._scroll_expeditions(shot) else stationary + 1
            if stationary >= 2:
                break
        else:
            raise RuntimeError("使魔探险领取扫描超过上限")
        self.log(f"使魔探险领取 {progress['claimed']} 份奖励")
        # 领取是从头扫到底的，派遣必须从顶部开始。
        self._rewind_expeditions()
        stationary = 0
        for _ in range(60):
            shot, page = self._expedition_page()
            accepted = self._dispatch_count(shot, page)
            if accepted is not None and accepted[0] == accepted[1]:
                break
            select = find_text(self._region(shot, (1120, 270, 1490, 875), 0.75), "点击选择使魔")
            if select:
                if accepted is None:
                    raise RuntimeError("无法确认当前已接取的探险数，未派遣")
                before, limit = accepted
                evidence = {"before": f"{before}/{limit}", "after": None}
                target = selected_card(parse_cards(page), select)
                if target:
                    evidence.update(mission=target.name, duration_seconds=target.duration)
                self.runner.details["expedition_dispatch"] = evidence
                self.tap(*center(select))
                # 裁剪区域识别常把按钮上的“一键派遣”读成“键派遣”（“一”是细笔画）；两种读法都认。
                self._click("一键派遣", (860, 730, 1200, 865), aliases=("键派遣",))
                success = self._text("成功率", (1200, 135, 1530, 285))
                if success is None:
                    raise RuntimeError("一键派遣后未显示成功率")
                evidence["success_rate_text"] = success.text
                team_shot = self.runner.last_decision_frame
                started = time.monotonic()
                self._click("出发", (1180, 730, 1510, 865))
                after = None
                for _ in range(6):
                    after_shot = self._screen()
                    after = self._dispatch_count(after_shot, self._hits(frame=after_shot))
                    if after is not None:
                        evidence["after"] = f"{after[0]}/{after[1]}"
                    if after == (before + 1, limit):
                        evidence["verification"] = "count_increased"
                        break
                    self.sleep(0.5)
                searched = False
                if after != (before + 1, limit) and target is not None and after == accepted:
                    searched = self._find_dispatched(target, accepted, evidence, started)
                if after != (before + 1, limit) and not searched:
                    # 运行器会保存最后一屏；读数无法确认派遣时，把之前的证据截图也留下。
                    for label, snapshot in (("list", shot), ("team", team_shot)):
                        if isinstance(snapshot, (bytes, Frame)):
                            try:
                                evidence[label + "_screenshot"] = self.runner._save_screenshot("expeditions_" + label, snapshot).name
                            except OSError as exc:
                                self.log(f"无法保存探险派遣截图：{exc}")
                    observed = evidence["after"] or "未读到"
                    raise RuntimeError(f"未核实探险派遣结果（出发前 {before}/{limit}，"
                                       f"出发后最后读数 {observed}），已停止后续派遣")
                progress["dispatched"] += 1
                stationary = 0
                if searched:
                    self._rewind_expeditions()
                continue
            stationary = 0 if self._scroll_expeditions(shot) else stationary + 1
            if stationary >= 2:
                break
        else:
            raise RuntimeError("使魔探险派遣扫描超过上限")
        self.log(f"使魔探险派遣 {progress['dispatched']} 队")
        return progress

    # ---- 任务页奖励 ----

    def claim_presence(self, options: dict) -> None:
        self._tasks("存在感")
        self._claim_task_rewards("存在感")

    def claim_weekly(self, options: dict) -> None:
        self._tasks("每周任务")
        self._claim_task_rewards("每周")

    @staticmethod
    def _reward_page(hits: list[Hit], label: str) -> bool:
        """是否停在奖励页上；回执还开着时不算。"""
        if find_text(hits, "已领取以下奖励") or find_text(hits, "点击空白处关闭"):
            return False
        period = "每日" if label == "存在感" else "每周"
        title = [h for h in hits if 280 <= h.x <= 570 and 180 <= h.y <= 320]
        current = [h for h in hits if 1080 <= h.x <= 1380 and 160 <= h.y < 240]
        return find_text(title, period) is not None and find_text(current, "当前存在感") is not None

    def _claim_task_rewards(self, label: str) -> None:
        for _ in range(5):
            hits = self._hits()
            buttons = [h for h in hits if h.text.strip() == "一键领取" and 1150 <= h.x <= 1400 and 230 <= h.y <= 320]
            if self._reward_page(hits, label) and len(buttons) == 1:
                self.tap(*center(buttons[0]))
                break
            self.sleep(0.5)
        else:
            raise RuntimeError(f"未确认{label}奖励页及其领取按钮，未提交领取")
        claimed = False
        compact = stable = 0
        retried = False
        for _ in range(10):
            hits = self._hits()
            close = self._receipt_close(hits)
            compact = compact + 1 if close and close != RECEIPT_BACKDROP else 0
            if close is not None:
                stable = 0
                if not claimed:
                    claimed = True
                    self.tap(*close, 1.0)
                elif compact >= 3 and not retried:
                    retried = True
                    self.log("奖励回执仍在，点击面板外空白处关闭")
                    self.tap(*RECEIPT_BACKDROP, 1.0)
                else:
                    self.sleep(0.5)
                continue
            stable = stable + 1 if self._reward_page(hits, label) else 0
            if claimed and stable >= 2:
                self.log(f"已领取{label}奖励")
                return
            self.sleep(0.5)
        if not claimed and stable >= 4:
            raise SkipTask(f"{label}奖励页保持稳定，未见本次领取回执")
        raise RuntimeError(f"{label}奖励领取后未能核实返回奖励页")


def run_flow(runner, step: dict):
    """执行一个游戏流程步骤，返回要写进任务明细的数据（可能为 None）。"""
    name = step["flow"]
    if name not in FLOWS:
        raise ValueError(f"未知游戏流程: {name}")
    return getattr(Game(runner), name)(step.get("options", {}))
