"""Shared observation, navigation and modal handling."""
import io
import re
import time
from pathlib import Path

from PIL import Image

from tiara import timings
from tiara.core.errors import NavigationError, SkipTask
from tiara.recognition.ocr import Hit, find_text, read_text
from tiara.recognition.vision import Frame, find_image
from .parsers import center, check_equipment

ASSETS = Path(__file__).resolve().parents[2] / "assets"
FULL = (0, 0, 1600, 900)
RECEIPT_BACKDROP = (1450, 740)
TASK_TABS = ("存在感", "每周任务", "使魔探险")
Page = tuple[Frame, list[Hit]]


class Navigation:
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
        started = time.monotonic()
        full = read_text(source, min_score=score)
        check_equipment(full)
        hits = full if box == FULL else self._region(source, box, score)
        timings.record("observation_completed", kind="text_region", region=list(box), min_score=score,
                       hit_count=len(hits), duration_ms=round((time.monotonic() - started) * 1000, 3))
        return hits

    def _text(self, needle: str, box: tuple[int, int, int, int] = FULL) -> Hit | None:
        return find_text(self._hits(box), needle)

    def _page(self) -> Page:
        frame = self._screen()
        return frame, self._hits(frame=frame)

    def _share_page(self, page: Page) -> None:
        self.runner.navigation_page = (*page, time.monotonic())

    def _take_entry_page(self) -> Page | None:
        # Only the first navigation decision can use the handoff. Polls always observe a new frame.
        page, self.runner.entry_page = self.runner.entry_page, None
        if page and time.monotonic() - page[2] <= 1.0:
            self.runner._check_cancel()
            self.runner.last_decision_frame = page[0]
            timings.record("observation_completed", kind="navigation_reused", duration_ms=0)
            return page[0], page[1]
        return None

    def _click(self, needle: str, box: tuple[int, int, int, int] = FULL, *, missing: str = "fail",
               aliases: tuple[str, ...] = (), frame: Frame | None = None, wait: float = 0.65) -> bool:
        """先在刚做过全屏检查的画面定位按钮，未唯一命中时再读取新画面。"""
        if frame is not None:
            matches = [h for h in self._region(frame, box, 0.75) if h.text.strip() == needle]
            if len(matches) == 1:
                self.tap(*center(matches[0]), wait)
                return True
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
        self.tap(*center(hit), wait)
        return True

    def _asset(self, frame: Frame, image: str, region: tuple[float, float, float, float], threshold: float = 0.94):
        """在画面里找内置的识别图片。"""
        match = find_image(frame, ASSETS, image, region=region, threshold=threshold)
        timings.record("template_matched", template=image, region=region, threshold=threshold, match=match)
        return match

    @staticmethod
    def _tabs_visible(tabs: list[Hit]) -> bool:
        return sum(find_text(tabs, label) is not None for label in ("主线", "活动", "挑战")) >= 2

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

    def _chapter_home(self, frame: Frame, hits: list[Hit]):
        # 全屏主线的白色小房子叠在章节背景上，背景亮时模板分数会下降。
        chapter = (any("章节进度" in h.text and h.x > 1250 and h.y < 220 for h in hits)
                   and any("章节任务" in h.text and h.x > 1250 and h.y > 740 for h in hits))
        return self._asset(frame, "navigation_home.png", (0.075, 0.015, 0.16, 0.13), 0.72 if chapter else 0.94)

    def _home(self, initial: Page | None = None) -> Page:
        """回到首页，并确认首页页签处于激活状态。"""
        clicked = closed_result = False
        early = False
        for _ in range(8):
            frame, hits = initial or self._page()
            initial = None
            first_check, early = early, False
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
                # 上一项已返回首页且中间没有输入时，只复核新画面。任务面板也会高亮首页。
                task_panel = len(self._task_tabs(hits)) >= 2
                if active and not task_panel and (clicked or self.runner.home_confirmed):
                    self.runner.home_confirmed = True
                    timings.record("page_observed", page="home", active=True, early=first_check)
                    self._share_page((frame, hits))
                    return frame, hits
                # 转场尚未结束时补足原等待，不在旧页面上立即重复点击。
                if first_check:
                    self.sleep(0.7)
                    continue
                early = not clicked
                self.tap(*center(hit), 1.8 if early else 2.5)
                clicked = True
                continue
            # 全屏章节用小房子图标代替顶部菜单：先点它回到关卡选择页，再走正常的首页页签。
            home = self._chapter_home(frame, hits)
            if home:
                self.log("通过章节首页图标恢复顶部导航")
                self.tap(home[0], home[1], 1.5)
                continue
            self.sleep(0.6)
        raise NavigationError("未确认顶部首页入口或首页激活状态，已停止导航")

    def _tasks(self, tab: str) -> None:
        """打开首页左侧任务面板的指定页签。"""
        page = self._take_entry_page()
        tabs = self._task_tabs(page[1]) if page else {}
        # 关卡详情没有任务页签，可直接用同一帧找首页；面板缺目标页签则重新观察。
        if not page or (tabs and tab not in tabs):
            page = self._page()
            tabs = self._task_tabs(page[1])
        if len(tabs) < 2:
            self._home(page)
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
    def _blocking_dialog(hits: list[Hit]) -> bool:
        center_words = "".join(h.text for h in hits if 320 <= h.x <= 1250 and 140 <= h.y <= 785)
        return any(word in center_words for word in (
            "网络连接中断", "重新连接", "网络异常", "连接超时", "游戏暂停", "继续游戏", "退出战斗", "重新登录", "网络正在重连"))
