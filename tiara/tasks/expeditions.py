"""Reward scanning, dispatch and verification of expedition slots."""
import re
import time

from PIL import ImageChops, ImageStat

from tiara import timings
from tiara.core.errors import NavigationError
from tiara.recognition.frame import Frame
from tiara.recognition.ocr import Hit, find_text
from .navigation import Navigation, Page
from .parsers import Card, center, freshly_running, parse_cards, selected_card


class Expeditions(Navigation):
    @staticmethod
    def _expedition_action(hits: list[Hit]) -> bool:
        return any(find_text(hits, word) for word in ("需要时间", "选择使魔", "领取奖励"))

    @staticmethod
    def _expedition_count(hits: list[Hit], *, record: bool = True) -> tuple[int, int] | None:
        """读左上角的“已接取的探险数 n/m”；读不出完整的比例时返回 None。"""
        header = sorted((h for h in hits if 260 <= h.x < 650 and 150 <= h.y < 215), key=lambda h: h.x)
        match = re.fullmatch(r"[·•●・]*已接[取收]的探险数[:：]?(\d{1,2})[/／](\d{1,2})",
                             re.sub(r"\s+", "", "".join(h.text for h in header)))
        if match:
            current, limit = map(int, match.groups())
            if 0 <= current <= limit and limit > 0:
                if record:
                    timings.record("resource_checked", resource="expeditions", value=current, limit=limit)
                return current, limit
        return None

    def _dispatch_count(self, shot: Frame, page: list[Hit]) -> tuple[int, int] | None:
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

    def _rewind_expeditions(self, shot: Frame | None = None) -> Frame | None:
        """第一次回顶就没有移动时，返回滑动前的画面用于确认单屏列表。"""
        for attempt in range(60):
            if shot is None:
                shot, _ = self._expedition_page()
            if not self._scroll_expeditions(shot, to_top=True):
                return shot if attempt == 0 else None
            shot = None
        raise RuntimeError("使魔探险列表未确认已返回顶部")

    def _find_dispatched(self, target: Card, before: tuple[int, int], evidence: dict, started: float,
                         current: Page, expected: set[str] | None) -> bool:
        """先查计数未变的这一屏和下方任务。找不到时再从顶部完整扫描。"""
        shot, page = current
        at_bottom = from_top = False
        running = set()
        for attempt in range(60):
            cards = parse_cards(page)
            # 只用本次出发后的画面证明整张列表在运行，不能把之前的计数当作派遣结果。
            if expected:
                names = {card.name for card in cards}
                if (not names or len(names) != len(cards) or not names <= expected
                        or any(card.state not in ("running", "partial") or card.remaining == 0 for card in cards)
                        or self._expedition_action(page)
                        or self._expedition_action(self._region(shot, (1120, 250, 1490, 875), 0.75))):
                    expected = None
                else:
                    running.update(card.name for card in cards if card.state == "running")
            match = freshly_running(cards, target, time.monotonic() - started)
            if match:
                evidence.update(verification="target_timer", remaining_seconds=match.remaining)
                self.log(f"已在「{target.name}」卡片核实派遣后的剩余时间")
                if expected and running == expected:
                    evidence["all_running"] = True
                    if len(self._task_tabs(page)) >= 2:
                        self._share_page((shot, page))
                    timings.record("page_observed", page="expedition_list", cards=len(expected),
                                   timers=len(running), dispatch_check="all_running_after_dispatch")
                elif attempt:
                    self._rewind_expeditions(shot)
                return True
            if at_bottom or any(card.name == target.name and card.state == "selectable" for card in cards):
                if from_top:
                    return False
                expected = None
                self._rewind_expeditions(shot)
                from_top, at_bottom = True, False
            else:
                at_bottom = not self._scroll_expeditions(shot)
            shot, page = self._expedition_page()
            count = self._dispatch_count(shot, page)
            if count is None:
                return False
            evidence["after"] = f"{count[0]}/{count[1]}"
            if count == (before[0] + 1, before[1]):
                evidence["verification"] = "count_increased"
                self._rewind_expeditions(shot)
                return True
            if count != before:
                return False
        return False

    def _scan_list(self, *, dispatch: bool, bottom: Frame | None = None, initial: Page | None = None):
        label = "点击选择使魔" if dispatch else "点击领取奖励"
        region = (1120, 270, 1490, 875) if dispatch else (1120, 250, 1490, 875)
        stationary = 0
        for _ in range(60):
            shot, page = initial or self._expedition_page()
            initial = None
            accepted = self._dispatch_count(shot, page) if dispatch else None
            if accepted is not None and accepted[0] == accepted[1]:
                return
            controls = self._region(shot, region, 0.75)
            button = find_text(controls, label)
            if button or not dispatch:
                if dispatch and accepted is None:
                    raise RuntimeError("无法确认当前已接取的探险数，未派遣")
                bottom = None
                yield shot, page, button, accepted, controls
            if button:
                stationary = 0
                continue
            # 领取已连续两次滑到底，回顶也未移动。前后两帧都没有派遣按钮就不用再扫一遍。
            if bottom is not None and accepted is not None and not find_text(self._region(bottom, region, 0.75), label):
                return
            bottom = None
            stationary = 0 if self._scroll_expeditions(shot) else stationary + 1
            if stationary >= 2:
                return
        raise RuntimeError("使魔探险派遣扫描超过上限" if dispatch else "使魔探险领取扫描超过上限")

    def _claim_reward(self, page, button):
        before = self._expedition_count(page)
        self.tap(*center(button), 0.6)
        for _ in range(5):
            hits = self._hits()
            if find_text(hits, "获得奖励"):
                self.tap(800, 740)
                return
            after = self._expedition_count(hits)
            if before and after and after[1] == before[1] and after[0] < before[0]:
                return
            self.sleep(0.4)
        raise RuntimeError("未确认使魔探险奖励领取成功")

    def _dispatch_team(self, shot, target: Card | None, button, before, expected: set[str] | None = None) -> dict:
        """返回本队的核验依据，计数增加和目标倒计时不能混用。"""
        evidence = {"before": f"{before[0]}/{before[1]}", "after": None}
        if target:
            evidence.update(mission=target.name, duration_seconds=target.duration)
        self.runner.details["expedition_dispatch"] = evidence
        self.tap(*center(button))
        self._click("一键派遣", (860, 730, 1200, 865), aliases=("键派遣",))
        success = self._text("成功率", (1200, 135, 1530, 285))
        if success is None:
            raise RuntimeError("一键派遣后未显示成功率")
        evidence["success_rate_text"] = success.text
        team_shot = self.runner.last_decision_frame
        started = time.monotonic()
        self._click("出发", (1180, 730, 1510, 865), frame=team_shot)
        unchanged = 0
        for _ in range(6):
            current = self._page()
            after = self._dispatch_count(*current)
            if after:
                evidence["after"] = f"{after[0]}/{after[1]}"
            if after == (before[0] + 1, before[1]):
                evidence["verification"] = "count_increased"
                return evidence
            unchanged = unchanged + 1 if after == before else 0
            if target and unchanged == 2:
                break
            self.sleep(0.5)
        if target and after == before and self._find_dispatched(target, before, evidence, started, current, expected):
            return evidence

        # The runner saves the last decision frame. Keep these two earlier frames as well.
        for label, snapshot in (("list", shot), ("team", team_shot)):
            if isinstance(snapshot, (bytes, Frame)):
                try:
                    path = self.runner.save_screenshot("expeditions_" + label, snapshot)
                    evidence[label + "_screenshot"] = self.runner.artifact_path(path)
                except OSError as exc:
                    self.log(f"无法保存探险派遣截图：{exc}")
        observed = evidence["after"] or "未读到"
        raise RuntimeError(f"未核实探险派遣结果（出发前 {evidence['before']}，"
                           f"出发后最后读数 {observed}），已停止后续派遣")

    def expeditions(self, options: dict) -> dict:
        self._tasks("使魔探险")
        for _ in range(4):
            initial = self._page()
            hits = initial[1]
            if not self._blocking_dialog(hits):
                initial_count = self._expedition_count(hits)
                if initial_count is not None or find_text(hits, "使魔探险将于"):
                    break
            self.sleep(0.6)
        else:
            raise RuntimeError("未确认已进入使魔探险页面")
        progress = {"claimed": 0, "dispatched": 0}
        self.runner.details["expeditions"] = progress
        seen, running = set(), set()
        top = reason = None
        action_visible = False
        scan_count = initial_count

        def inspect(page, controls):
            nonlocal reason, action_visible
            if progress["claimed"] and (not scan_count or self._expedition_count(page, record=False) != scan_count):
                reason = "claim_count_changed"
                return ()
            action_visible = action_visible or self._expedition_action(page) or self._expedition_action(controls)
            cards = parse_cards(page)
            names = tuple(card.name for card in cards)
            if len(set(names)) != len(names):
                reason = "duplicate_cards"
                return ()
            # 状态没读清的标题也保留，后续重建名单时不能漏掉它。
            seen.update(names)
            if not names or any(card.state == "unknown" for card in cards):
                reason = "unclear_cards"
            # 屏幕边缘可能只有标题。相邻屏必须读到同名卡片的倒计时，不能仅凭 3/10 判断。
            running.update(card.name for card in cards if card.state == "running")
            return names

        for _, page, button, _, controls in self._scan_list(dispatch=False, initial=initial):
            if button:
                self._claim_reward(page, button)
                progress["claimed"] += 1
                # 领取会移除卡片。只看最后一次领取后的列表，每屏及回顶都须实读到相同的新计数。
                if scan_count:
                    scan_count = (scan_count[0] - 1, scan_count[1])
                seen.clear()
                running.clear()
                top = reason = None
                action_visible = False
            elif reason in (None, "unclear_cards"):
                names = inspect(page, controls)
                if top is None:
                    top = names
        self.log(f"使魔探险领取 {progress['claimed']} 份奖励")
        if not reason and not action_visible and seen != running:
            reason = "missing_timer"
        bottom = self._rewind_expeditions()
        # 列表可能从中间打开；回顶后必须确实回到同一批卡片，才算扫完了整张列表。
        first = self._expedition_page()
        if reason in (None, "unclear_cards"):
            controls = [] if action_visible else self._region(first[0], (1120, 270, 1490, 875), 0.75)
            if inspect(first[1], controls) != top and top and reason != "claim_count_changed":
                reason = "top_changed"
        if not reason and progress["claimed"] and len(seen) != scan_count[0]:
            reason = "unclear_cards"
        expected = seen if not reason else None
        if not reason and action_visible:
            reason = "action_visible"
        timings.record("page_observed", page="expedition_list", cards=len(seen), timers=len(running),
                       claimed=progress["claimed"], dispatch_check=reason or "all_running")
        if not reason:
            if len(self._task_tabs(first[1])) >= 2:
                self._share_page(first)
            self.log("使魔探险列表均在进行中，无需再次下滑")
            return progress
        verified = set()
        for shot, page, button, count, _ in self._scan_list(dispatch=True, bottom=bottom, initial=first):
            target = selected_card(parse_cards(page), button)
            if expected and len(expected) != count[0]:
                expected = None
            roster = expected
            # 初扫不清时，只用本轮逐队核实过的任务名补齐。最后一队仍须在出发后
            # 重新看齐全部倒计时，并排除两种识别范围内的领取和派遣按钮。
            if (reason == "unclear_cards" and target and count == scan_count
                    and len(verified) == progress["dispatched"] == count[0] - 1):
                names = verified | {target.name}
                if len(names) == count[0] and seen <= names:
                    roster = names
            evidence = self._dispatch_team(shot, target, button, count, roster)
            progress["dispatched"] += 1
            if evidence["verification"] == "target_timer" and count == scan_count:
                verified.add(evidence["mission"])
            if evidence.get("all_running"):
                evidence["roster"] = "verified_dispatches" if reason == "unclear_cards" else "initial_scan"
                self.log("已核实全部探险卡片的倒计时，跳过回顶和重复扫描")
                break
        self.log(f"使魔探险派遣 {progress['dispatched']} 队")
        return progress
