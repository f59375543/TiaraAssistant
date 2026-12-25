"""Login, social, shop and task-panel rewards."""
import re
import time

from PIL import ImageChops, ImageStat

from tiara import timings
from tiara.core.errors import NavigationError, SkipTask
from tiara.recognition.ocr import Hit, find_text
from .navigation import Navigation, RECEIPT_BACKDROP
from .parsers import center, check_equipment


class Rewards(Navigation):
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

    @classmethod
    def _resonance_page(cls, hits: list[Hit]) -> bool:
        sidebar = {h.text.strip() for h in hits if h.x < 210 and 240 <= h.y <= 520}
        return ({"崩坏屋", "共鸣屋", "回收屋"} <= sidebar
                and not find_text(hits, "取消") and not cls._blocking_dialog(hits))

    def _shop(self, entry: str, box: tuple[int, int, int, int]) -> None:
        page = self._take_entry_page() or self._page()
        if entry == "礼包商店" and self._resonance_page(page[1]):
            self.tap(100, 195, 1.0)
            if self._text("礼包商店", (160, 145, 1440, 410)):
                self.log("从共鸣屋直接返回商店")
                self._click(entry, box, frame=self.runner.last_decision_frame, wait=1.2)
                return
            # 转场慢时，先用原本要给 _home 的新画面复查一次入口。
            page = self._page()
            if not self._blocking_dialog(page[1]) and not find_text(page[1], "取消"):
                matches = [h for h in self._region(page[0], box, 0.75) if h.text.strip() == entry]
                if len(matches) == 1:
                    timings.record("page_observed", page="gift_shop_entry", rechecked=True)
                    self.tap(*center(matches[0]), 1.2)
                    return
        self._home(page)
        self.tap(1240, 68, 1.5)
        for _ in range(5):
            if self._text("礼包商店", (160, 145, 1440, 410)):
                self._click(entry, box, frame=self.runner.last_decision_frame, wait=1.2)
                return
            self.sleep(0.7)
        raise RuntimeError("未进入商店首页")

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
            started = time.monotonic()
            home = any("首页" in hit.text and 750 <= hit.x <= 900 and hit.y < 135 for hit in hits)
            page = "home" if home else self._birthday_stage(hits) or self._login_page(hits)
            if page:
                timings.record("page_observed", page=page, duration_ms=round((time.monotonic() - started) * 1000, 3))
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
                # 后续导航仍会看新画面；中间有任何输入都会清除此标记。
                self.runner.home_confirmed = len(self._task_tabs(hits)) < 2
                self.log(f"签到、连登与角色生日奖励处理完成，共领取 {len(claimed)} 份")
                return {"claimed": len(claimed), "pages": claimed}
            self.sleep(0.6)
        if pending:
            raise RuntimeError(f"已提交{pending}领取，但未确认领取结果")
        raise RuntimeError("每日登录奖励处理超过检查上限，未确认返回首页")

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

    def _receipt_page(self, stable: int, label: str = ""):
        # 首帧和最终确认看整屏。中间只认页头；出现回执或页头不全时，在同一帧查弹窗和按钮。
        if stable not in (1, 2):
            return self._page()
        frame = self._screen()
        header = self._region(frame, (0, 0, 1600, 370), 0.75)
        ready = self._reward_heading(header, label) if label else self._mailbox(header)
        if ready and not any(find_text(header, text) for text in
                             ("已领取以下奖励", "领取成功", "提示", "活动代币", "装备已满")):
            return frame, header
        return frame, self._hits(frame=frame)

    def _social_page(self, entry, bounds, wait, ready, failure, initial=None):
        left, top, right, bottom = bounds
        page = self._home(initial)
        entering_guild = False
        for _ in range(8):
            frame, hits = page or self._page()
            page = None
            if ready(hits):
                timings.record("page_observed", page=entry, visible=True)
                return frame, hits
            if entering_guild:
                # 转场时顶部仍能读到“社交”。再看一帧，避免刚进社团就重新打开菜单。
                entering_guild = False
                continue
            target = next((h for h in hits if h.text.strip() == entry
                           and left <= h.x <= right and top <= h.y <= bottom), None)
            if target:
                self.tap(*center(target), wait)
                entering_guild = entry == "我的社团"
            elif self._dismiss_notice(hits) or self._dismiss_card(frame):
                continue
            else:
                social = next((h for h in hits if h.text.strip() == "社交"
                               and 1280 <= h.x <= 1450 and 40 <= h.y <= 140), None)
                if social:
                    self.tap(*center(social), 1.5)
                else:
                    self.sleep(0.6)
        raise RuntimeError(failure)

    def claim_mail(self, options: dict) -> dict:
        _, hits = self._social_page("我的消息", (650, 390, 1000, 520), 1, self._mailbox,
                                    "未确认我的消息邮箱页面，未领取邮件")
        buttons = [h for h in hits if h.text.strip() == "一键领取" and 1320 <= h.x <= 1560 and 125 <= h.y <= 225]
        if len(buttons) != 1:
            raise RuntimeError("未确认邮箱的一键领取按钮，未领取邮件")
        self.tap(*center(buttons[0]), 0.2)
        claimed = notice_closed = False
        stable = 0
        for _ in range(12):
            frame, hits = self._receipt_page(stable)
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
                self._home((frame, hits))
                if claimed:
                    self.log("邮件附件领取完成")
                    return {"claimed": True}
                if notice_closed or any(find_text(hits, text) for text in ("暂无邮件", "没有邮件", "没有可领取附件")):
                    raise SkipTask("邮箱没有可领取附件")
                raise SkipTask("邮箱已稳定返回，未见本次附件领取回执")
            self.sleep(0.5)
        raise RuntimeError("邮件领取后未回到邮箱，未确认处理结果")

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

    def _guild_ready(self, hits):
        if self._guild_info(hits) or self._guild_reward_dialog(hits):
            return True
        if any(any(word in h.text for word in ("尚未加入社团", "未加入任何社团", "未加入社团"))
               for h in hits if 200 <= h.x <= 1400 and 150 <= h.y <= 800):
            self._home()
            raise SkipTask("尚未加入社团，跳过社团每日奖励")
        return False

    def claim_guild_daily(self, options: dict) -> dict:
        frame, hits = self._take_entry_page() or self._page()
        # 上次可能停在成功提示或领取弹窗上：接着处理，不重复提交。
        resuming = self._guild_success(hits)
        if not resuming and not self._guild_reward_dialog(hits):
            frame, hits = self._social_page("我的社团", (700, 240, 1020, 370), 1.5, self._guild_ready,
                                            "未确认我的社团信息页面，未领取社团奖励", (frame, hits))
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
                        self._home((frame, hits))
                        raise SkipTask(f"社团每日奖励当前状态为「{label}」，跳过领取")
                    # “不可领”“明日再来”单独出现不能说明领取成功，要配合成功提示或“已领”。
                    if acknowledged or label in ("已领", "已领取"):
                        evidence = "社团弹窗显示「奖励领取成功」" if acknowledged else f"社团页显示「{label}」"
                        self.log(f"已确认昨日社团贡献奖励领取成功：{evidence}")
                        self._home((frame, hits))
                        return {"claimed": True, "verification": evidence}
                buttons = [h for h in status if h.text.strip() == "可领"]
                if states == {"可领"} and len(buttons) == 1 and not opened and not submitted:
                    self.tap(*center(buttons[0]), 0.6)
                    opened = True
            self.sleep(0.5)
            frame, hits = self._page()
        if submitted:
            raise RuntimeError("已提交社团奖励领取，但未能核实领取结果，请查看失败截图")
        raise RuntimeError("未确认社团奖励可领取，未提交领取")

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
        self._shop("崩坏屋", (1000, 175, 1450, 410))
        self._click("共鸣屋", (0, 240, 225, 520))
        page = self._page()
        remaining, before_label = self._refresh_status(self._region(page[0], (1010, 145, 1410, 235), 0.75))
        timings.record("resource_checked", resource="free_refresh", value=remaining)
        evidence = {"before": remaining, "before_label": before_label, "submitted": False}
        self.runner.details["refresh_resonance"] = evidence
        if remaining == 0:
            if self._resonance_page(page[1]):
                self._share_page(page)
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
            page = self._page()
            after, label = self._refresh_status(self._region(page[0], (1010, 145, 1410, 235), 0.75))
            timings.record("resource_checked", resource="free_refresh", value=after)
            evidence.update(after=after, after_label=label)
            # 最后一次免费刷新之后标题会直接变成付费价格，要连续两帧一致才接受。
            if after == remaining - 1 and (label != "消耗1零时之种" or previous == label):
                if self._resonance_page(page[1]):
                    self._share_page(page)
                return
            previous = label
            self.sleep(0.5)
        raise RuntimeError("刷新后剩余次数未准确减少一次，无法确认刷新成功")

    @staticmethod
    def _gift_positions(hits: list[Hit]):
        # 只比较商品文字和位置，忽略价格、倒计时和购买按钮。
        return sorted((name, h.x, h.y) for h in hits
                      if re.fullmatch(r"[\u3400-\u9fff]{3,}", name := re.sub(r"\s+", "", h.text))
                      and name not in ("已售罄", "已售完", "已购买", "剩余时间", "限购次数"))

    def free_gift(self, options: dict) -> None:
        self._shop("礼包商店", (420, 165, 860, 410))
        self._click("吼美礼包", (0, 245, 230, 550))
        region = (230, 180, 1500, 820)
        previous = None
        positions = []
        stationary = 0
        for attempt in range(8):
            shot = self._screen()
            card_hits = self._region(shot, region, 0.75)
            check_equipment(card_hits)
            title = find_text(card_hits, "零时馈礼")
            if title and title.y <= 380:
                self._hits(frame=shot)
                break
            current = shot.image.crop(region)
            names = self._gift_positions(card_hits)
            compare_names = len({name for name, _, _ in names}) >= 2
            if compare_names:
                unchanged = len(names) == len(positions) and all(
                    name == old and abs(x - old_x) < 12 and abs(y - old_y) < 12
                    for (name, x, y), (old, old_x, old_y) in zip(names, positions))
            else:
                unchanged = previous is not None and max(ImageStat.Stat(ImageChops.difference(previous, current)).mean) < 2
            stationary = stationary + 1 if unchanged and not title else 0
            timings.record("page_observed", page="gift_list", swipes=attempt, stationary=stationary,
                           comparison="names" if compare_names else "pixels", title_visible=title is not None)
            if stationary >= 2 or attempt == 7:
                raise SkipTask("未找到零时馈礼")
            previous, positions = current, names
            # 被遮住的卡片只向上移到可检查价格和购买按钮的位置。
            distance = min(475, title.y - 260) if title else 475
            self.swipe(900, 775, 900, 775 - distance)
        card_x = title.x
        card = [hit for hit in card_hits if abs(hit.x - card_x) < 250 and title.y <= hit.y < title.y + 440]
        price = next((hit for hit in card if re.fullmatch(r"[×xX*]\s*0", hit.text.strip())), None)
        timings.record("resource_checked", resource="free_gift", zero_price_visible=price is not None)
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

    def claim_presence(self, options: dict) -> None:
        self._tasks("存在感")
        self._claim_task_rewards("存在感")

    def claim_weekly(self, options: dict) -> None:
        self._tasks("每周任务")
        self._claim_task_rewards("每周")

    @staticmethod
    def _reward_heading(hits: list[Hit], label: str) -> bool:
        period = "每日" if label == "存在感" else "每周"
        title = [h for h in hits if 280 <= h.x <= 570 and 180 <= h.y <= 320]
        current = [h for h in hits if 1080 <= h.x <= 1380 and 160 <= h.y < 240]
        return find_text(title, period) is not None and find_text(current, "当前存在感") is not None

    @classmethod
    def _reward_page(cls, hits: list[Hit], label: str) -> bool:
        """是否停在奖励页上；回执还开着时不算。"""
        if find_text(hits, "已领取以下奖励") or find_text(hits, "点击空白处关闭"):
            return False
        visible = cls._reward_heading(hits, label)
        timings.record("page_observed", page=label, visible=visible)
        return visible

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
        receipt_deadline = time.monotonic() + 6
        claimed = False
        compact = stable = 0
        retried = False
        for _ in range(10):
            frame, hits = self._receipt_page(0 if claimed else stable, label)
            close = self._receipt_close(hits)
            compact = compact + 1 if close and close != RECEIPT_BACKDROP else 0
            if close is not None:
                stable = 0
                if not claimed or (compact >= 3 and not retried):
                    # 紧凑回执的提示文字在面板内，和普通回执一样点面板外的空白。
                    retried = claimed
                    claimed = True
                    self.tap(*RECEIPT_BACKDROP, 1.0)
                else:
                    self.sleep(0.5)
                continue
            stable = stable + 1 if self._reward_page(hits, label) else 0
            if claimed and stable >= 2:
                break
            if not claimed and stable >= 4 and time.monotonic() >= receipt_deadline:
                break
            self.sleep(0.5)
        if stable < (2 if claimed else 4):
            raise RuntimeError(f"{label}奖励领取后未能核实返回奖励页")
        if len(self._task_tabs(hits)) >= 2 and not self._blocking_dialog(hits):
            self._share_page((frame, hits))
        if not claimed:
            raise SkipTask(f"{label}奖励页保持稳定，未见本次领取回执")
        self.log(f"已领取{label}奖励")
