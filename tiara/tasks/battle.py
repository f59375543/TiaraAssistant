"""Stage selection, allowances, battle input and settlement."""
import re
import time
from dataclasses import dataclass

from tiara import timings
from tiara.config import LOAD_WAIT
from tiara.core.errors import NavigationError, SkipTask
from tiara.device.adb import AdbError, AdbTransportError
from tiara.recognition.frame import Frame
from tiara.recognition.ocr import (
    Hit, double_stamina, find_text, integer_after, map_page, read_stamina_hud, stage_labels, stamina,
)
from .navigation import Navigation
from .parsers import StaminaTooLow, center, weapon_plan

TITLE_CARD_TAP_AFTER = 10.0
TITLE_CARD_WAIT = 40.0
TITLE_CARD_TAP_POINT = (150, 570)
COMBAT_TRANSITION_WAIT = 12.0
FIRST_CLEAR_MIN_STAMINA = 25
BONUS_COST_BOX = (760, 635, 1415, 730)
STAGE_LABEL = re.compile(r"(?:\d+-\d+|BONUS)", re.I)


@dataclass
class _Settlement:
    confirmed: bool = False
    checks: int = 0
    map_frames: int = 0


class Battle(Navigation):
    _map_view = None

    def _open_activities(self) -> None:
        """从已确认的首页进入战斗，识别关卡页签并切到活动。"""
        self.tap(955, 70, 1.5)
        home_retries = 0
        guide_closed = tab_tried = castle_tried = False
        last_castle = None
        for _ in range(12):
            # 活动选择页右侧的图案和关卡地图的重置按钮位置重合，盲点可能误入别的活动。
            shot = self._screen()
            if last_castle:
                # 转场首帧可能还留着原来的城堡。只补一帧，再按新页面决定是否需要点击。
                image, point = last_castle
                last_castle = None
                current = self._asset(shot, image, (0.72, 0.16, 1, 0.3))
                if current and current[:2] == point and min(shot.pixels[point[1], point[0]]) >= 195:
                    timings.record("observation_completed", kind="castle_transition", duration_ms=0)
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
                self._click("活动", (35, 175, 185, 490), frame=shot)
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
            if home := self._chapter_home(frame, hits):
                self.tap(home[0], home[1], 1.5)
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
                last_castle = image, reset[:2]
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

    @staticmethod
    def _rift_entry(hits: list[Hit], stage: str) -> Hit | None:
        labels = [h for h in hits if 570 <= h.x < 1520 and 160 <= h.y < 740]
        familiar = find_text(labels, "使魔的爱")
        axis = find_text(labels, "虚轴之庭")
        if familiar and familiar.x < 990 and axis:
            return familiar if stage == "使魔的爱" else axis
        return None

    @classmethod
    def _familiar_detail(cls, hits: list[Hit]) -> bool:
        return (any(h.text.strip() == "使魔的爱" and 735 <= h.x < 1050 and 140 <= h.y < 230 for h in hits)
                and find_text(hits, "今日剩余次数") is not None
                and not cls._blocking_dialog(hits) and not find_text(hits, "取消"))

    def _rift(self, stage: str) -> Hit:
        """打开多元裂缝，返回地图上目标关卡的位置。"""
        page = self._take_entry_page() if stage == "虚轴之庭" else None
        page = page or self._page()
        if stage == "虚轴之庭" and self._familiar_detail(page[1]):
            self.tap(70, 168, 1.2)
            page = self._page()
            hits = page[1]
            if not find_text(hits, "今日剩余次数") and not self._blocking_dialog(hits):
                if entry := self._rift_entry(hits, stage):
                    self.log("从使魔的爱返回多元裂缝，直接进入虚轴之庭")
                    return entry
        self._home(page)
        self._open_activities()
        # 入口通常在首屏下方；列表可能保留上次的位置，到底后仍反向查到顶部。
        bottom = None
        for start, end in ((740, 440), (350, 650)):
            previous = bottom
            if bottom:
                self.swipe(1290, start, 1290, end, 650, 0.8)
            for attempt in range(1 if bottom else 0, 9):
                shot = self._screen()
                full = self._hits(frame=shot)
                if self._dismiss_closed_activity(full):
                    previous = None
                    continue
                hits = [h for h in full if h.text.strip() == "多元裂缝"
                        and 925 <= h.x < 1535 and 180 <= h.y < 875]
                if len(hits) != 1:
                    hits = self._region(shot, (925, 180, 1535, 875), 0.65)
                hit = find_text(hits, "多元裂缝")
                if hit:
                    if hit.y < 210:
                        self.swipe(1290, 350, 1290, 650, 650, 0.8)
                        continue
                    self.tap(*center(hit), 1.0)
                    for _ in range(6):
                        shot = self._screen()
                        full = self._hits(frame=shot)
                        if self._dismiss_closed_activity(full):
                            raise SkipTask("多元裂缝当前不在活动时间内")
                        labels = [h for h in full if h.text.strip() in ("使魔的爱", "虚轴之庭")]
                        if len(labels) == 2 and (entry := self._rift_entry(labels, stage)):
                            return entry
                        stages = self._region(shot, (550, 150, 1535, 740), 0.65)
                        if entry := self._rift_entry(stages, stage):
                            return entry
                        self.sleep(0.6)
                    raise RuntimeError("点击多元裂缝后未确认关卡地图，已停止导航")
                visible = [h for h in hits if not any(label in h.text for label in ("重置时间", "剩余时间", "展示时间"))]
                unchanged = (previous and visible and len(previous) == len(visible)
                             and all(a.text == b.text and abs(a.y - b.y) < 12 for a, b in zip(previous, visible)))
                if unchanged or attempt == 8:
                    bottom = visible
                    break
                previous = visible
                self.swipe(1290, start, 1290, end, 650, 0.8)
        raise RuntimeError("活动列表双向查找后仍未找到多元裂缝，请确认入口是否开放")

    @staticmethod
    def _axis_map(hits: list[Hit]) -> bool:
        header = [h for h in hits if 1290 <= h.x <= 1580 and 150 <= h.y <= 240]
        launch = [h for h in hits if 770 <= h.x <= 965 and 575 <= h.y <= 735]
        # 蓝色三角上的“出击”可能被识别成上下两个字。
        return find_text(header, "虚轴之庭") is not None and (
            find_text(launch, "出击") is not None or {"出", "击"} <= {h.text.strip() for h in launch})

    def _open_quick_detail(self, stage: str, *, after_result: bool = False) -> None:
        entry = None
        if after_result:
            for _ in range(8):
                hits = self._hits()
                if not find_text(hits, "战斗结算") and not self._blocking_dialog(hits):
                    if find_text(hits, "选择助战好友"):
                        return
                    if stage == "虚轴之庭" and self._axis_map(hits):
                        self.tap(850, 660)
                        return
                    entry = self._rift_entry(hits, stage)
                    if entry or self._combat_map(hits):
                        break
                self.sleep(0.5)
            else:
                raise RuntimeError("快捷结算已确认一次，但未确认已离开结算页")
        hit = entry or self._rift(stage)
        if stage == "使魔的爱":
            # 文字在可点击的关卡图标上方。
            self.tap(hit.x + hit.width // 2, hit.y + hit.height + 75, 1.2)
            return
        self.tap(*center(hit))
        for _ in range(6):
            if self._axis_map(self._hits()):
                self.tap(850, 660)
                return
            self.sleep(0.6)
        raise RuntimeError("未确认虚轴之庭地图，未点击出击")

    def _quick_allowance(self, stage: str, *, allow_zero: bool = False) -> int:
        label = "今日剩余次数" if stage == "使魔的爱" else "今日免费"
        for _ in range(8):
            page = self._page()
            hits = self._region(page[0], (735, 145, 1450, 850), 0.75)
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
                timings.record("resource_checked", resource="quick_allowance", stage=stage, value=remaining)
                if stage == "使魔的爱" and (allow_zero or remaining == 0) and self._familiar_detail(page[1]):
                    self._share_page(page)
                elif (stage == "虚轴之庭" and remaining == 0 and self._combat_map(page[1])
                      and not self._blocking_dialog(page[1]) and not find_text(page[1], "取消")):
                    self._share_page(page)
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
            self._open_quick_detail(stage, after_result=True)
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
        """核对场数和体力，提交一次快捷战斗并点击结算确认。"""
        self._click("快捷战斗", (1040, 740, 1440, 870), frame=self.runner.last_decision_frame)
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
                return count
        raise RuntimeError("快捷战斗后未识别到结算")

    def _activity(self, *, locate_bonus: bool) -> Hit | None:
        """进入开放中的难度 B 活动；直接刷本时一并定位 BONUS。"""
        self._open_activities()
        # 活动图案随版本变化，用难度 B 标签及其附近的剩余时间标签识别。只有右列会滚动，并保留上次的位置。
        midpoint = 800

        def priority(tag: Hit) -> tuple[int, int]:
            return (0, 0) if tag.x < midpoint else (1, tag.y)

        excluded = set()
        top = None
        for start, end in ((350, 650), (740, 440)):
            previous = top
            if top:
                self.swipe(1290, start, 1290, end, 650, 0.8)
            for attempt in range(1 if top else 0, 9):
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
                                self._home((shot, full))
                                self._open_activities()
                                reopened = True
                                break
                            labels = stage_labels(shot, "BONUS" if locate_bonus else None, complete=True)
                            if any(STAGE_LABEL.fullmatch(re.sub(r"\s+", "", h.text)) for h in labels):
                                return self._stage_hit(labels, "BONUS") if locate_bonus else None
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
                    top = signature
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

    @staticmethod
    def _stage_hit(labels: list[Hit], name: str) -> Hit | None:
        matches = [h for h in labels if re.sub(r"\s+", "", h.text).upper() == name.upper()]
        return matches[0] if len(matches) == 1 else None

    def _stage_map(self, name: str):
        # 只有上一关不用打开详情时，原图才仍有效。未找到下一关时必须重新截图。
        if self._map_view is not None:
            previous, shot, labels = self._map_view
            if previous != name and shot is self.runner.last_decision_frame and self._stage_hit(labels, name):
                self._map_view = name, shot, labels
                return shot, labels
        shot = self._screen()
        labels = stage_labels(shot, name)
        self._map_view = name, shot, labels
        return shot, labels

    def _rank_s(self, hit: Hit) -> bool:
        x, y = hit.x + hit.width // 2, hit.y
        if hit.score < 0.9 or y + 207 > 900:
            return False
        box = ((x + 8) / 1600, (y + 144) / 900, (x + 80) / 1600, (y + 207) / 900)
        return self._asset(self.runner.last_decision_frame, "stage_rank_s.png", box, 0.96) is not None

    def _stage(self, name: str, initial: Hit | None = None) -> list[Hit] | None:
        """在关卡地图上打开指定关卡（如 1-1 或 BONUS）的详情。"""
        attempts, card = 0, {}
        while attempts < 6:
            if initial is not None:
                hit, initial = initial, None
            else:
                shot, labels = self._stage_map(name)
                hit = self._stage_hit(labels, name)
            if hit:
                if name != "BONUS" and self._rank_s(hit):
                    self.log(f"{name} 地图已确认 S 评级，跳过详情")
                    timings.record("page_observed", page="stage_map", stage=name, rank="S")
                    return None
                # 关卡名印在关卡图标正上方。
                self.tap(hit.x + hit.width // 2, hit.y + 110, 1.2)
                detail = self._hits((735, 145, 1040, 265))
                if self._matches_title(detail, name) and find_text(detail, "最高得分"):
                    return detail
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

    def _first_clear_stage(self, name: str, options: dict, initial: Hit | None = None) -> bool:
        """最高得分为 0 的关卡先打通一次，返回是否实际打了首通。"""
        detail = self._stage(name, initial)
        if detail is None:
            return False
        score = integer_after(detail, "最高得分")
        # 正分足以跳过。可能消耗体力的零分仍在新画面上核实。
        if not score:
            for _ in range(5):
                detail = self._hits((745, 145, 1030, 265))
                if self._matches_title(detail, name):
                    score = integer_after(detail, "最高得分")
                    if score is not None:
                        break
                self.sleep(0.5)
            else:
                raise RuntimeError(f"无法识别 {name} 最高得分，未判断是否需首通")
        self.log(f"{name} 最高得分 {score}，{'开始首通' if score == 0 else '已通关'}")
        timings.record("resource_checked", resource="stage_score", stage=name, value=score)
        if score == 0:
            self._start_stage(name, options)
            return True
        self.tap(70, 168, 1.2)
        return False

    def _optional_stage(self, name: str, *, after_clear: bool) -> Hit | None:
        """仅实际首通后需要等解锁动画。已确认的图标直接用于下一次打开详情。"""
        if after_clear:
            self.sleep(2.0)
        missing = 0
        for _ in range(5):
            shot, hits = self._stage_map(name)
            labels = {re.sub(r"\s+", "", h.text).upper() for h in hits}
            page = map_page(shot)
            if page is None:
                # 聊天文字会遮住页码。只在同屏多个不同关卡编号都指向第二页时采信。
                numbers = {label for label in labels if re.fullmatch(r"\d+-\d+", label)}
                on_page_two = len(numbers) >= 2 and all(label.startswith("2-") for label in numbers)
            else:
                on_page_two = page[0] == 2 and 2 <= page[1] <= 6
            if on_page_two and name.upper() in labels:
                if hit := self._stage_hit(hits, name):
                    self.log(f"第二页已出现 {name}，继续检查首通")
                    return hit
                missing = 0
            elif on_page_two and any(label == "BONUS" or re.fullmatch(r"2-\d+", label) for label in labels):
                missing += 1
                if missing >= 2:
                    self.log(f"已重复检查第二页，当前未出现 {name}")
                    return None
            else:
                missing = 0
            self.sleep(0.8)
        raise RuntimeError(f"未确认第二页地图，无法判断是否出现 {name}")

    def _confirmed_stamina(self, *, doubled: bool = False, initial: Frame | None = None) -> int:
        """连续两帧读到同一个数值才采信；切换显示的途中可能只读得到“270”里的“70”。"""
        previous = None
        ordinary_only = doubled
        label = "双倍体力" if doubled else "普通体力"
        # 刚确认的首页、地图或关卡详情可以作第一帧，后续复核始终重新截图。
        for attempt in range(20):
            reuse = attempt == 0 and initial is not None
            started = time.monotonic()
            hits = read_stamina_hud(initial if reuse else self._screen())
            ordinary = stamina(hits)
            double = double_stamina(hits) if ordinary is None else None
            value = double if doubled else ordinary
            timings.record("resource_checked", resource="double_stamina" if doubled else "stamina",
                           value=value, confirmed=value is not None and value == previous, reused=reuse,
                           display="ordinary" if ordinary is not None else "double" if double is not None else "unreadable")
            if value is not None and value == previous:
                self.log(f"{label}复核：{value}（连续两帧一致；OCR：{' / '.join(h.text for h in hits)}）")
                return value
            previous = value
            ordinary_only = ordinary_only and ordinary is not None
            if not doubled and not reuse and value is not None:
                # 普通体力会轮换显示。首个有效读数的截图和识别也计入两次采样的间隔。
                remaining = 0.4 - (time.monotonic() - started)
                if remaining > 0:
                    self.sleep(remaining)
            elif not reuse or value is not None:
                self.sleep(0.4)
        if ordinary_only:
            raise SkipTask("顶部持续只显示普通体力，已跳过额外 BONUS")
        raise RuntimeError(f"无法连续确认{label}，未使用本次识别结果（顶部可能正在切换显示）")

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
        foreground = self.device.foreground_package() == self.device.package
        timings.record("observation_completed", kind="foreground", active=foreground)
        if not foreground:
            raise RuntimeError("游戏已离开前台或前台状态不明，已停止战斗输入，请重新启动游戏")

    def _interrupted_frame(self, serial: str) -> list[Hit] | None:
        """两个战斗输入之间再看一眼画面；战斗已经结束或被打断时返回这一帧。"""
        self._check_combat_foreground(serial)
        hits = self._hits(recover_transport=False)
        if (self._blocking_dialog(hits) or not self._combat_hud(hits)
                or find_text(hits, "战斗结算") or find_text(hits, "失败")):
            return hits
        return None

    def _settle_frame(self, state: _Settlement, hits: list[Hit], showing_result: bool, serial: str) -> bool:
        state.checks += 1
        if state.confirmed:
            buttons = any(700 <= h.x <= 1170 and 700 <= h.y <= 825 and h.text.strip() in ("确定", "再次挑战")
                          for h in hits)
            returned = not showing_result and not buttons and self._combat_map(hits)
            state.map_frames = state.map_frames + 1 if returned else 0
            if state.map_frames == 2:
                self.log("已确认战斗结算，返回关卡地图")
                return True
        elif confirm := self._result_button(hits):
            self._check_combat_foreground(serial)
            # A transport error can follow a delivered tap. Keep this flag across reconnects.
            state.confirmed = True
            state.checks = 0
            self.tap(*center(confirm), 1.0)
        if state.checks >= 8:
            if state.confirmed:
                raise RuntimeError("结算确认已发送，但未确认返回关卡地图")
            raise RuntimeError("已发现战斗结算，但未完整确认结算按钮")
        self.sleep(0.6)
        return False

    def _reconnect_battle(self, attempts: int, error: AdbTransportError) -> int:
        for attempt in range(attempts + 1, 3):
            self.log(f"战斗中 ADB 连接中断，尝试重新连接（{attempt}/2）：{error}")
            timings.record("recovery_started", kind="battle", attempt=attempt)
            recovered = False
            try:
                self.sleep(1.5)
                self.device.connect(rediscover=False)
            except AdbError as failure:
                error = failure
            else:
                recovered = True
                return attempt
            finally:
                timings.record("recovery_finished", kind="battle", attempt=attempt, success=recovered)
        raise RuntimeError("战斗中 ADB 连接中断，已用完两次重连机会") from error

    def _combat(self, options: dict) -> None:
        """打完一场：按配置发送战斗输入，直到确认结算并回到关卡地图。"""
        combat = options.get("combat", {})
        weapons = list(weapon_plan(combat).items())
        max_cycles = int(combat.get("max_cycles", 24))
        movement_ms = int(combat.get("movement_ms", 6500))
        hold_ms = int(combat.get("hold_ms", 900))
        move = combat.get("mode", "move_shoot") == "move_shoot"
        passive = not move and all(weapon["mode"] == "off" for _, weapon in weapons)
        self.log("战斗按键：" + "，".join(f"{slot}={weapon.get('mode', 'off')}" for slot, weapon in weapons))
        serial = self.device.serial
        cycle = reconnects = 0
        entry_checks = 8
        transition_deadline = None
        once_sent: set[str] = set()
        settlement = None
        pending = None
        while True:
            self.runner._check_cancel()
            try:
                self._check_combat_foreground(serial)
                hits = pending if pending is not None else self._hits(recover_transport=False)
                pending = None
                if self._blocking_dialog(hits):
                    raise NavigationError("战斗中出现暂停或连接提示，已停止输入")
                if settlement is None and find_text(hits, "失败"):
                    raise RuntimeError("体力本战斗失败")
                showing_result = find_text(hits, "战斗结算") is not None
                if settlement is None and showing_result:
                    settlement = _Settlement()
                if settlement is not None:
                    if self._settle_frame(settlement, hits, showing_result, serial):
                        return
                    continue
                start = time.monotonic()
                visible = self._combat_hud(hits)
                timings.record("page_observed", page="combat_hud", visible=visible,
                               duration_ms=round((time.monotonic() - start) * 1000, 3))
                if not visible:
                    if cycle == 0:
                        entry_checks -= 1
                        if not entry_checks:
                            raise RuntimeError("未确认战斗画面，已停止战斗输入")
                        self.sleep(0.6)
                        continue
                    # 血条消失到结算页之间会显示加载图，只观察，不发送战斗输入。
                    if transition_deadline is None:
                        transition_deadline = start + COMBAT_TRANSITION_WAIT
                        self.log("战斗画面消失，等待结算或恢复战斗")
                    remaining = transition_deadline - start
                    if remaining <= 0:
                        raise RuntimeError("战斗画面消失后未等到结算或恢复，已停止战斗输入")
                    self.sleep(min(0.6, remaining))
                    continue
                transition_deadline = None
                if cycle == 0:
                    first_hud = start
                    self.log("已确认战斗画面，开始当前战斗输入")
                if cycle >= max_cycles:
                    raise RuntimeError("体力本战斗超时，已停止后续刷取")
                if not passive:
                    self._check_combat_foreground(serial)
                cycle += 1
                if passive:
                    wait = movement_ms / 1000
                    # 实测约 40 秒确认结算。后段在长等待中途多看一帧，识别时间计入本轮。
                    if start - first_hud >= 30 and wait >= 4:
                        deadline = time.monotonic() + wait
                        self.sleep(wait / 2)
                        pending = self._interrupted_frame(serial)
                        if pending is not None:
                            continue
                        wait = max(0, deadline - time.monotonic())
                    self.sleep(wait)
                    continue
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
                reconnects = self._reconnect_battle(reconnects, error)
                entry_checks = 4
                if settlement is not None:
                    settlement.map_frames = 0

    def _entry_balance(self, minimum: int) -> int:
        page = self._take_entry_page()
        if page and not self.runner.entry_after_claim:
            # 领奖成功时面板余额可能还未刷新，旧帧只用于定位首页。
            value = stamina(read_stamina_hud(page[0]))
            if value is not None and value < minimum - 1:
                timings.record("resource_checked", resource="stamina", value=value, confirmed=False, source="panel")
                self.sleep(0.4)
                current = stamina(read_stamina_hud(self._screen()))
                timings.record("resource_checked", resource="stamina", value=current,
                               confirmed=current == value, source="panel")
                if current == value:
                    self.log(f"任务面板普通体力 {value}，连续两帧一致，无需返回首页")
                    return value
                page = None
        frame, _ = self._home(page)
        return self._confirmed_stamina(initial=frame)

    def _farm_stamina(self, *, first_clear: bool = False, entering: bool = False, initial: Frame | None = None) -> int:
        minimum = FIRST_CLEAR_MIN_STAMINA if first_clear else 50
        balance = self._entry_balance(minimum) if entering else self._confirmed_stamina(initial=initial)
        if balance < minimum:
            self.runner.details["low_stamina"] = balance
            if first_clear:
                raise SkipTask(f"普通体力 {balance} 不足 {minimum}，已停止自动首通")
            raise StaminaTooLow(balance)
        return balance

    def _bonus_cost(self) -> int:
        # 使用刚刚确认体力的那一帧，确保余额和消耗对应同一个开关状态。
        detail = self._hits(BONUS_COST_BOX, frame=self.runner.last_decision_frame)
        cost = integer_after(detail, "消耗体力")
        if cost not in (50, 100):
            raise RuntimeError("无法确认 BONUS 详情页消耗为 50 或 100，未开战")
        return cost

    def _prepare_bonus(self, initial: Frame | None = None, *, map_balance: int | None = None) -> None:
        """按当前普通体力决定是否开双倍券：100 点起用券，50–99 点普通刷取。"""
        first_cost = None
        if initial is not None:
            detail = self._region(initial, BONUS_COST_BOX, 0.75)
            if sum("消耗体力" in h.text.replace(" ", "") for h in detail) == 1:
                first_cost = integer_after(detail, "消耗体力")
        # 只用紧邻地图的双帧余额预选券。切换后的余额、价格必须重新核实才能开战。
        preselect = map_balance is not None and map_balance >= 100 and first_cost == 50
        balance = map_balance if preselect else self._farm_stamina(initial=initial)
        same_price = False
        for attempt in range(3):
            expected = 100 if balance >= 100 else 50
            if (attempt == 0 and preselect) or self._bonus_cost() != expected:
                self.tap(1375, 680)
            elif attempt == 0 and first_cost == expected:
                same_price = True
                break
            balance = self._farm_stamina()
            if self._bonus_cost() != expected:
                raise RuntimeError("双倍券开关与详情页消耗无法确认，未开战")
            if (balance >= 100) == (expected == 100):
                break
        else:
            raise RuntimeError("普通体力在用券阈值附近反复变化，未开战")
        timings.record("resource_checked", resource="bonus_cost", value=expected, confirmed=True,
                       reused=same_price, preselected=preselect)
        self.log(f"BONUS 开战核对：普通体力 {balance}，双倍券{'开启' if expected == 100 else '关闭'}，详情页消耗 {expected}")

    def _start_stage(self, name: str, options: dict, *, extra_bonus: bool = False,
                     map_balance: int | None = None) -> None:
        """在关卡详情页开战并打完。开战前再核对一次体力。"""
        if name == "BONUS":
            if extra_bonus and self._confirmed_stamina(doubled=True) < 50:
                raise SkipTask("当前双倍体力不足 50，已跳过额外 BONUS")
            self._prepare_bonus(initial=None if extra_bonus else self.runner.last_decision_frame,
                                map_balance=map_balance)
        else:
            detail_cost = integer_after(self._hits((760, 635, 1050, 730)), "消耗体力")
            if detail_cost is None or detail_cost < 0:
                raise RuntimeError(f"无法识别 {name} 消耗体力")
            balance = self._farm_stamina(first_clear=True)
            if balance < detail_cost:
                raise SkipTask(f"体力不足以挑战 {name}")
        self._click("选择助战好友", (725, 745, 1090, 865),
                    frame=self.runner.last_decision_frame if name == "BONUS" else None)
        self.tap(530, 325)
        self._click("开战", (820, 765, 1240, 885))
        self.sleep(float(options.get("load_wait", LOAD_WAIT)))
        self._combat(options)
        if name != "BONUS":
            self.runner.details.setdefault("settled_stages", []).append(name)
            timings.record("page_observed", page="stage_settled", stage=name)
            # 估算只决定是否提前读余额，实际停刷仍需连续两帧确认。
            if balance - detail_cost < FIRST_CLEAR_MIN_STAMINA:
                remaining = self._confirmed_stamina(initial=self.runner.last_decision_frame)
                if remaining < FIRST_CLEAR_MIN_STAMINA:
                    self.runner.details["low_stamina"] = remaining
                    raise StaminaTooLow(remaining)

    def _run_bonus(self, options: dict, initial: Hit | None, *, extra_bonus: bool = False,
                   map_balance: int | None = None) -> None:
        self._stage("BONUS", initial)
        self._start_stage("BONUS", options, extra_bonus=extra_bonus, map_balance=map_balance)

    def bonus_double_stamina(self, options: dict) -> dict:
        frame, _ = self._home()
        self._farm_stamina(initial=frame)
        balance = self._confirmed_stamina(doubled=True)
        if balance < 50:
            raise SkipTask(f"当前双倍体力 {balance} 不足 50，已跳过额外 BONUS")
        bonus = self._activity(locate_bonus=True)
        self.log(f"当前双倍体力 {balance}，准备额外一次 BONUS")
        self._run_bonus(options, bonus, extra_bonus=True)
        self.runner.details["bonus_double_stamina"] = {"runs": 1, "initial_double_stamina": balance, "max_runs": 1}
        try:
            final_stamina = self._confirmed_stamina(initial=self.runner.last_decision_frame)
        except RuntimeError as exc:
            # 战斗已经在地图上结算完；余额读不到，不该把这一轮变成可重试的失败。
            final_stamina = None
            self.log(f"额外 BONUS 已完成，结算后余额读取失败：{exc}")
        return {"runs": 1, "stop_reason": "daily_extra_completed", "initial_double_stamina": balance,
                "final_stamina": final_stamina, "max_runs": 1}

    def _clear_stages(self, options: dict) -> None:
        # 进入活动前已确认首通门槛，实际开战前 _start_stage 还会核对当时的余额和消耗。
        for name in ("1-1", "1-2", "1-3", "2-1"):
            cleared = self._first_clear_stage(name, options)
        # 下一关可能要到 2-1 通关后才出现，所以通关后重新看地图。
        for number in range(2, 9):
            name = f"2-{number}"
            hit = self._optional_stage(name, after_clear=cleared)
            if hit is None:
                return
            cleared = self._first_clear_stage(name, options, hit)
        raise RuntimeError("第二页首通检查达到安全上限，未开始 BONUS")

    def stamina_farm(self, options: dict) -> dict:
        first_clear = options.get("first_clear", "auto") in (True, "auto")
        self._farm_stamina(first_clear=first_clear, entering=True)
        bonus = self._activity(locate_bonus=not first_clear)
        runs = 0
        limit = int(options.get("max_runs", 20))
        try:
            if first_clear:
                self._clear_stages(options)
            while limit == 0 or runs < limit:
                map_balance = None
                if first_clear or runs:
                    balance = self._farm_stamina(initial=self.runner.last_decision_frame)
                    # 用刚确认余额的地图重新定位，不能沿用上一场的坐标。
                    labels = stage_labels(self.runner.last_decision_frame, "BONUS")
                    bonus = self._stage_hit(labels, "BONUS")
                    if bonus:
                        map_balance = balance
                        timings.record("observation_completed", kind="bonus_map_reused", duration_ms=0)
                self._run_bonus(options, bonus, map_balance=map_balance)
                runs += 1
                self.runner.details["stamina_farm"] = {"runs": runs, "max_runs": limit, "min_stamina": 50}
                self.log(f"第 {runs} 次 BONUS 已完成，继续检查普通体力")
        except StaminaTooLow as exc:
            if not runs and not self.runner.details.get("settled_stages"):
                raise
            self.log(f"BONUS 已完成 {runs} 次；{exc}")
            return {"runs": runs, "stop_reason": "stamina_below_minimum", "final_stamina": exc.balance,
                    "max_runs": limit, "min_stamina": 50}
        self.log(f"BONUS 已达到本次上限 {limit} 次")
        return {"runs": runs, "stop_reason": "max_runs_reached", "max_runs": limit, "min_stamina": 50}
