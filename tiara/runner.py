"""任务执行引擎：今日计划、步骤执行、当日记录与运行报告。"""
from __future__ import annotations

import errno
import json
import threading
import time
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from . import ocr, timings
from .adb import AdbInputDenied, AdbTransportError, Device
from .config import execution_day, schedule_matches
from .vision import Frame, find_image, template_path, VisionError

KEEP_DAYS = 45
RESULT_STATUSES = ("success", "partial", "failed", "cancelled")


class Cancelled(Exception):
    """用户请求停止。"""


class SkipTask(Exception):
    def __init__(self, message: str = "", *, decision_frame: bytes | Frame | None = None):
        super().__init__(message)
        self.decision_frame = decision_frame


class NavigationError(RuntimeError):
    """导航失败；之后的界面操作需要先恢复。"""


class DayChanged(NavigationError):
    """任务日已刷新：后面的任务要按新的一天重新查看计划，不尝试恢复导航。"""


class EquipmentFull(RuntimeError):
    def __init__(self):
        super().__init__("装备仓库已满，请整理装备后重新运行")


class BreakRepeat(Exception):
    pass


class RunBusyError(RuntimeError):
    """另一个进程正占用这个安装目录的运行锁。"""


def load_latest_report(run_dir: Path) -> dict | None:
    """读取最新一份格式完整的运行报告；损坏或没写完的文件跳过。"""
    def well_formed(rows) -> bool:
        return all(isinstance(row, dict) and isinstance(row.get("status"), str)
                   and any(isinstance(row.get(field), str) and row[field] for field in ("name", "id")) for row in rows)

    for path in sorted(Path(run_dir).glob("run_*.json"), reverse=True):
        try:
            report = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError, RecursionError):
            continue
        if (isinstance(report, dict) and report.get("status") in RESULT_STATUSES
                and isinstance(report.get("finished_at"), str)
                and all(isinstance(rows, list) and well_formed(rows) for rows in (report.get("tasks"), report.get("not_run", [])))):
            return report
    return None


def write_json(path: Path, value) -> None:
    """先写临时文件再替换，避免中断时留下半个文件。"""
    temporary = path.with_suffix(".tmp")
    try:
        temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _independent(steps: list[dict]) -> bool:
    """只含等待和截图的步骤不依赖当前画面，导航失败后仍然可以执行。"""
    return all(step["type"] in ("sleep", "screenshot") or
               (step["type"] == "repeat" and _independent(step["steps"])) for step in steps)


def _summary(status: str, message: str, details: dict) -> str:
    """把流程返回的明细写成一句话结果。一个任务里带几种流程时，后面的说明覆盖前面的。"""
    farm, extra = details.get("stamina_farm"), details.get("bonus_double_stamina")
    quick, popups, expeditions = details.get("quick_battle"), details.get("dismiss_login_popups"), details.get("expeditions")
    if farm and status == "success":
        reason = (f"普通体力 {farm['final_stamina']} 不足 {farm['min_stamina']}"
                  if farm["stop_reason"] == "stamina_below_minimum" else "达到配置次数上限")
        message = f"BONUS 完成 {farm['runs']} 次；{reason}"
    if extra and status == "success":
        message = "额外 BONUS 已完成 1 次" + (f"；兑换 {extra['double_spent']} 双倍体力，补充 {extra['restored_stamina']} 体力"
                                          if extra.get("double_spent") else "")
    elif quick and status == "success":
        message = f"快捷战斗完成 {quick['battles']} 场（确认 {quick['operations']} 次）；剩余免费次数 {quick['remaining_free']}"
    elif popups and status == "success":
        message = popups["message"]
    elif expeditions:
        count = f"已领取 {expeditions['claimed']} 份探险奖励，已派遣 {expeditions['dispatched']} 队"
        message = count if status == "success" else f"{message}（{count}）"
    return message


class Runner:
    def __init__(self, config: dict, base: str | Path, *, device: Device | None = None, log=print,
                 sleep=None, cancel: threading.Event | None = None, now=datetime.now):
        self.config = config
        # 解析成真实路径：系统给出的 8.3 短路径会让“目录是否为链接”之类的判断出错。
        self.base = Path(base).resolve()
        self.log = log
        self.cancel = cancel or threading.Event()
        self._sleep = sleep or self.cancel.wait
        self._now = now
        self._device = device
        if device is not None:
            device.cancel = self.cancel
        self.templates = (self.base / config["runtime"].get("template_dir", "templates")).resolve()
        self.run_dir = (self.base / config["runtime"].get("run_dir", "logs")).resolve()
        self.state_path = self.base / "state.json"
        self.attempts = self.base / ".daily-attempts"
        self.details: dict = {}
        self.last_decision_frame: bytes | Frame | None = None
        self._action_day: date | None = None
        self._action_task: str | None = None
        self._screen_size: tuple[int, int] | None = None

    @property
    def device(self) -> Device:
        if self._device is None:
            self._device = Device(self.config["emulator"])
            self._device.cancel = self.cancel
        return self._device

    @property
    def today(self) -> date:
        return execution_day(self.config["runtime"], self._now())

    # ---- 今日计划 ----

    def preview(self, task_ids=None, force: bool = False) -> list[dict]:
        """按配置顺序给出每个任务的状态与原因。"""
        if task_ids is not None:
            if not task_ids:
                raise RuntimeError("未选择任何任务")
            unknown = set(task_ids) - {task["id"] for task in self.config["tasks"]}
            if unknown:
                raise RuntimeError("未知任务 ID: " + "、".join(sorted(unknown)))
        today = self.today
        done = set(self._load_state().get(today.isoformat(), []))
        items = []
        for task in self.config["tasks"]:
            every_run = task["frequency"] == "every_run"
            if task_ids and task["id"] not in task_ids:
                status, reason = "not_selected", "本次只运行指定任务"
            elif not task["enabled"] and not task_ids:
                status, reason = "disabled", "未启用"
            elif not force and not schedule_matches(task["schedule"], today):
                status, reason = "outside_schedule", "今天不在执行日期内"
            elif not every_run and task["id"] in done:
                status, reason = "completed", "今天已完成，自动跳过"
            elif not every_run and self._attempt_path(task["id"], today).exists():
                status, reason = "attempted", "今天已尝试，未确认完成；重置后可重试"
            else:
                status, reason = "pending", "每次运行" if every_run else "待执行"
            items.append({"id": task["id"], "name": task["name"], "status": status, "reason": reason})
        return items

    # ---- 运行 ----

    @contextmanager
    def exclusive(self):
        """同一安装目录同时只允许一个流程运行或重置；进程退出时操作系统会释放这把锁。"""
        import msvcrt
        with (self.base / ".task-run.lock").open("a+b") as handle:
            handle.seek(0)
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise RunBusyError("另一个流程正在运行或重置，请等待结束") from exc
                raise
            yield

    def run(self, *, task_ids=None, force: bool = False) -> dict:
        with self.exclusive():
            result = self._run(task_ids, force)
            if result["status"] != "nothing_to_do":
                stamp = self._now().strftime("%Y%m%d_%H%M%S_%f")
                write_json(self.run_dir / f"run_{stamp}_{uuid4().hex[:12]}.json", result)
        return result

    def _run(self, task_ids, force: bool) -> dict:
        stop_on_error = self.config["runtime"].get("stop_on_error", False)
        preview = self.preview(task_ids, force)
        self._prune_attempts()
        tasks = [task for task, item in zip(self.config["tasks"], preview) if item["status"] == "pending"]
        result: dict = {"started_at": self._now().isoformat(timespec="seconds"), "tasks": [],
                        "mode": "selected" if task_ids else "daily", "force": force,
                        "not_run": [item for item in preview if item["status"] != "pending"]}
        self.log("运行模式：指定任务测试" if task_ids and force else
                 "运行模式：指定任务" if task_ids else "运行模式：每日流程")
        if task_ids:
            for item in result["not_run"]:
                if item["id"] in task_ids:
                    self.log(f"{item['name']}: {item['reason']}")
        else:
            completed = [item["name"] for item in result["not_run"] if item["status"] == "completed"]
            if completed:
                self.log("今天已完成，自动跳过：" + "、".join(completed))
        self.log(f"本次待执行 {len(tasks)} 项；失败后{'停止' if stop_on_error else '继续后续任务'}")
        if not tasks:
            self.log("当前没有待执行任务")
            result.update(status="nothing_to_do", finished_at=self._now().isoformat(timespec="seconds"))
            return result
        ocr.set_legacy_upscale(self.config["runtime"].get("ocr_legacy_upscale", False))
        timings.reset()
        self.run_dir.mkdir(parents=True, exist_ok=True)
        emulator_started = False
        try:
            try:
                self._check_cancel()
                self.device.connect()
            except Cancelled:
                raise
            except AdbTransportError:
                if not self.device.emulator_path:
                    raise
                self.log("ADB 尚未连接，正在启动模拟器")
                emulator_started = True
                self.device.start_emulator()
                self.device.wait_until_ready()
            if not self.device.installed():
                raise RuntimeError(f"游戏未安装: {self.device.package}")
            self._screen_size = self.device.size()
            self.log(f"已连接 {self.device.serial}，画面 {self._screen_size[0]}×{self._screen_size[1]}")
            navigation_lost = False
            block_reason = "导航未恢复，后续界面任务保留待办"
            for index, task in enumerate(tasks):
                self._check_cancel()
                if navigation_lost and not _independent(task["steps"]):
                    result["not_run"].append({"id": task["id"], "name": task["name"], "status": "stopped_after_error",
                                              "reason": block_reason})
                    continue
                row, blocker = self._run_task(task, force, result)
                if row is None:
                    continue
                result["tasks"].append(row)
                status = row["status"]
                if status == "cancelled":
                    break
                if status == "failed" and (result.get("attention_required") or task.get("required", False) or stop_on_error):
                    reason = (result["attention_required"]["message"] if result.get("attention_required") else
                              "前置任务失败，无法继续" if task.get("required", False) else "前项失败，已按配置停止")
                    self.log(reason)
                    result["not_run"].extend({"id": later["id"], "name": later["name"],
                                              "status": "stopped_after_error", "reason": reason}
                                             for later in tasks[index + 1:])
                    break
                if blocker is not None:
                    # 导航失败后先试一次回首页（任务日刷新、模拟器拒绝输入除外）：确认回到首页才继续后面的界面任务。
                    navigation_lost = not (isinstance(blocker, NavigationError) and not isinstance(blocker, DayChanged)
                                           and any(not _independent(later["steps"]) for later in tasks[index + 1:])
                                           and self._recover_navigation(result))
                    if navigation_lost:
                        block_reason = result["attention_required"]["message"] if result.get("attention_required") else block_reason
                        self.log("后续界面任务保留待办，独立诊断步骤可继续")
                elif status == "failed" and index + 1 < len(tasks):
                    self.log("当前任务失败，继续后续任务")
        except Cancelled:
            result["cancelled"] = True
        except Exception as exc:
            result["setup_error"] = str(exc)
            self.log(f"连接或启动失败: {exc}")
        finally:
            if emulator_started and (self.cancel.is_set() or self.config["emulator"].get("stop_after_run", False)):
                try:
                    self.device.stop_emulator()
                except Exception as exc:
                    result["cleanup_error"] = str(exc)
                    self.log(f"关闭模拟器失败：{exc}")
        result["timing"] = timings.snapshot()
        if result["tasks"]:
            timing = result["timing"]
            self.log(f"观察用时：截图 {timing['screenshot_calls']} 次 {timing['screenshot_seconds']:.1f} 秒；"
                     f"OCR {timing['ocr_calls']} 次 {timing['ocr_seconds']:.1f} 秒")
        result["finished_at"] = self._now().isoformat(timespec="seconds")
        failed = bool(result.get("setup_error") or result.get("cleanup_error")) or any(
            row["status"] == "failed" for row in result["tasks"])
        result["status"] = "cancelled" if result.get("cancelled") else ("failed" if failed else "success")
        if result.get("cancelled") or result.get("setup_error"):
            recorded = {row["id"] for row in result["tasks"] + result["not_run"]}
            reason = "运行已停止，本项尚未开始" if result.get("cancelled") else "设备准备失败，本项尚未开始"
            result["not_run"].extend({"id": task["id"], "name": task["name"], "status": "not_started", "reason": reason}
                                     for task in tasks if task["id"] not in recorded)
        if result.get("cancelled"):
            self.log("任务已停止")
        return result

    def _run_task(self, task: dict, force: bool, result: dict) -> tuple[dict | None, Exception | None]:
        """执行一个任务。返回 (报告行, 让导航失效的异常)；任务没轮到执行时报告行为 None 并记入未执行。"""
        def skipped(status: str, reason: str) -> tuple[dict | None, Exception | None]:
            result["not_run"].append({"id": task["id"], "name": task["name"], "status": status, "reason": reason})
            return None, None

        self.details, self.last_decision_frame = {}, None
        self._action_day = self._action_task = None
        started_at, started_clock = self._now(), time.monotonic()
        task_day = self.today
        if not force and not schedule_matches(task["schedule"], task_day):
            return skipped("outside_schedule", "任务日已变化")
        if task["frequency"] == "once_per_day":
            if not self._claim_attempt(task["id"], task_day):
                self.log(f"{task['name']}: 今天已执行，自动跳过")
                return skipped("attempted", "今天已执行，自动跳过")
            self._action_day, self._action_task = task_day, task["id"]
        evidence: dict = {}
        skip_frame, blocker = None, None
        try:
            self.log(f"开始: {task['name']}")
            self._steps(task["steps"])
            self._check_cancel()
            status, message = "success", "完成"
            self._mark_done(task["id"], task_day)
        except Cancelled:
            result["cancelled"] = True
            status, message = "cancelled", "执行中已停止，未确认完成"
        except SkipTask as exc:
            status, message, skip_frame = "skipped", str(exc), exc.decision_frame
        except EquipmentFull as exc:
            status, message = "failed", str(exc)
            result["attention_required"] = {"code": "equipment_full", "message": message}
            self.log("需要处理：" + message)
        except Exception as exc:
            status, message = "failed", str(exc)
            blocker = exc if isinstance(exc, (NavigationError, AdbInputDenied)) else None
        self._action_day = self._action_task = None
        if status == "failed" or skip_frame is not None:
            try:
                frame = self.last_decision_frame if status == "failed" else skip_frame
                evidence["screenshot"] = self._save_screenshot(task["id"] + ("_error" if status == "failed" else "_skipped"), frame).name
                evidence["screenshot_source"] = "decision" if frame is not None else "after_error"
                if result.get("attention_required") and status == "failed":
                    result["attention_required"]["screenshot"] = str(self.run_dir / evidence["screenshot"])
            except Exception as exc:
                self.log(f"任务截图保存失败: {exc}")
        message = _summary(status, message, self.details)
        self.log(f"{task['name']}: {status} {message}")
        row = {"id": task["id"], "name": task["name"], "status": status, "message": message,
               "started_at": started_at.isoformat(timespec="milliseconds"),
               "finished_at": self._now().isoformat(timespec="milliseconds"),
               "duration_seconds": round(time.monotonic() - started_clock, 3), **evidence}
        if self.details:
            row["details"] = dict(self.details)
        return row, blocker

    def _recover_navigation(self, result: dict) -> bool:
        """导航失败后试一次回首页；确认首页已激活才算恢复，后面的界面任务才能继续。"""
        from .flows import Game
        self.log("导航失败，尝试回到首页")
        try:
            Game(self)._home()
        except Cancelled:
            raise
        except EquipmentFull as exc:
            result["attention_required"] = {"code": "equipment_full", "message": str(exc)}
            self.log("需要处理：" + str(exc))
            return False
        except Exception as exc:
            self.log(f"未能回到首页：{exc}")
            return False
        self.log("已确认回到首页，继续后续任务")
        return True

    def _check_cancel(self) -> None:
        if self.cancel.is_set():
            raise Cancelled()

    def sleep(self, seconds: float) -> None:
        self._check_cancel()
        self._sleep(max(0, seconds))
        self._check_cancel()

    def _size(self) -> tuple[int, int]:
        if self._screen_size is None:
            self._screen_size = self.device.size()
        return self._screen_size

    # ---- 输入：每次提交前后检查任务日 ----

    def check_action_day(self) -> None:
        self._check_cancel()
        if self._action_day and self._action_day != self.today:
            raise DayChanged("任务日已刷新，已停止继续输入，请重新查看任务计划")
        self.last_decision_frame = None

    def _finish_action_day(self) -> None:
        if self._action_day is None or self._action_task is None:
            return
        finished = self.today
        if finished != self._action_day:
            self._claim_attempt(self._action_task, finished)
            self.details["day_change"] = {"started_day": str(self._action_day), "finished_day": str(finished)}
            raise DayChanged("输入提交期间任务日已刷新，已保留当日尝试记录以避免重复提交")

    def _input(self, action, *args) -> None:
        self.check_action_day()
        try:
            action(*args)
        finally:
            self._finish_action_day()

    def _scaled(self, x: float, y: float) -> tuple[int, int]:
        """1600×900 画面坐标换算成截图像素。"""
        width, height = self._size()
        return min(width - 1, max(0, round(x * width / 1600))), min(height - 1, max(0, round(y * height / 900)))

    def _point(self, x: float, y: float) -> tuple[int, int]:
        """0–1 的比例坐标换算成截图像素。"""
        width, height = self._size()
        return min(width - 1, round(x * width)), min(height - 1, round(y * height))

    def tap(self, x: float, y: float, wait: float = 0) -> None:
        self._input(self.device.tap, *self._scaled(x, y))
        self.sleep(wait)

    def swipe(self, x1: float, y1: float, x2: float, y2: float, duration_ms: int = 450, wait: float = 0) -> None:
        self._input(self.device.swipe, *self._scaled(x1, y1), *self._scaled(x2, y2), duration_ms)
        self.sleep(wait)

    def key(self, code: int, wait: float = 0) -> None:
        self._input(self.device.key, code)
        self.sleep(wait)

    # ---- 步骤 ----

    def _steps(self, steps: list[dict], *, nested: bool = False) -> None:
        # 多步任务在明细里记录进度，失败时能看出走到了第几步。
        progress = {"completed": 0, "total": len(steps)} if not nested and len(steps) > 1 else None
        if progress:
            self.details["steps"] = progress
        for step in steps:
            self._check_cancel()
            self._step(step)
            if progress:
                progress["completed"] += 1

    def _step(self, step: dict) -> None:
        kind = step["type"]
        if kind == "launch_game":
            self._input(self.device.launch_game)
            self.sleep(float(step.get("wait", 15)))
        elif kind == "sleep":
            self.sleep(float(step["seconds"]))
        elif kind == "key":
            self.key(int(step.get("code", 4)))
        elif kind == "tap":
            self._input(self.device.tap, *self._point(step["x"], step["y"]))
            self.sleep(float(step.get("wait", 0.5)))
        elif kind == "swipe":
            self._input(self.device.swipe, *self._point(step["x1"], step["y1"]), *self._point(step["x2"], step["y2"]),
                        int(step.get("duration_ms", 400)))
            self.sleep(float(step.get("wait", 0.5)))
        elif kind == "screenshot":
            self._save_screenshot(step.get("name", "manual"))
        elif kind == "game_flow":
            from .flows import run_flow
            details = run_flow(self, step)
            if details is not None:
                self.details[step["flow"]] = details
        elif kind == "repeat":
            for _ in range(step["times"]):
                try:
                    self._steps(step["steps"], nested=True)
                except BreakRepeat:
                    break
        elif kind == "if_image":
            found = self._wait_image(step)
            self._steps(step.get("then" if found else "else", []), nested=True)
        else:  # wait_image / tap_image
            found = self._wait_image(step)
            if not found:
                behavior = step.get("on_missing", "fail")
                if behavior == "skip_task":
                    raise SkipTask(f"未找到 {step['image']}")
                if behavior == "break_repeat":
                    raise BreakRepeat()
                if behavior == "fail":
                    raise RuntimeError(f"未找到图像 {step['image']}")
            elif kind == "tap_image":
                x, y, score = found
                width, height = self._size()
                x += round(float(step.get("offset_x", 0)) * width)
                y += round(float(step.get("offset_y", 0)) * height)
                self.log(f"找到 {step['image']}，匹配度 {score:.3f}")
                if not (0 <= x < width and 0 <= y < height):
                    raise RuntimeError("图像点击偏移超出画面")
                self._input(self.device.tap, x, y)
                self.sleep(float(step.get("wait", 0.5)))

    def _wait_image(self, step: dict):
        """反复截屏找图，直到找到或超时。期间最后一帧保留下来，失败时作为截图证据。"""
        self._check_cancel()
        self.last_decision_frame = None
        path = template_path(self.templates, step["image"])
        if not path.is_file():
            if step.get("on_missing", "fail") == "fail":
                raise VisionError(f"缺少截图模板: {path}")
            self.log(f"缺少可选模板 {path.name}，按步骤设置跳过")
            return None
        deadline = time.monotonic() + float(step.get("timeout", self.config["runtime"].get("image_timeout", 12)))
        while True:
            self._check_cancel()
            frame = self.device.screen()
            self.last_decision_frame = frame
            found = find_image(frame, self.templates, step["image"], region=tuple(step.get("region", [0, 0, 1, 1])),
                               threshold=float(step.get("threshold", 0.88)))
            if found or time.monotonic() >= deadline:
                return found
            self.sleep(min(0.6, max(0, deadline - time.monotonic())))

    def _save_screenshot(self, name: str, frame: bytes | Frame | None = None) -> Path:
        safe = "".join(character for character in name if character.isalnum() or character in "_-") or "capture"
        path = self.run_dir / f"{self._now():%Y%m%d_%H%M%S_%f}_{uuid4().hex[:8]}_{safe}.png"
        path.parent.mkdir(parents=True, exist_ok=True)
        if frame is None:
            frame = self.device.screen()
        path.write_bytes(frame.png if isinstance(frame, Frame) else frame)
        self.log(f"截图已保存: {path}")
        return path

    # ---- 当日记录 ----

    def _load_state(self) -> dict[str, list[str]]:
        try:
            state = json.loads(self.state_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            raise RuntimeError(f"无法读取执行记录 {self.state_path}：{exc}") from exc
        if not isinstance(state, dict) or any(not isinstance(ids, list) or not all(isinstance(item, str) for item in ids)
                                              for ids in state.values()):
            raise RuntimeError(f"执行记录格式错误：{self.state_path}")
        return state

    def _mark_done(self, task_id: str, day: date) -> None:
        state = self._load_state()
        state.setdefault(day.isoformat(), [])
        if task_id in state[day.isoformat()]:
            return
        state[day.isoformat()].append(task_id)
        oldest = date.fromordinal(self.today.toordinal() - KEEP_DAYS).isoformat()
        for key in list(state):
            if key < oldest:
                del state[key]
        write_json(self.state_path, state)

    def _attempt_path(self, task_id: str, day: date) -> Path:
        return self.attempts / day.isoformat() / task_id

    def _claim_attempt(self, task_id: str, day: date) -> bool:
        """为每天一次的任务占位；已经完成或已经占过位则返回 False。"""
        if task_id in self._load_state().get(day.isoformat(), []):
            return False
        marker = self._attempt_path(task_id, day)
        marker.parent.mkdir(parents=True, exist_ok=True)
        try:
            marker.touch(exist_ok=False)
        except FileExistsError:
            return False
        return True

    def _prune_attempts(self) -> None:
        """清理 45 天前的占位文件：只删零字节文件，目录空了才删目录。"""
        root = self.attempts
        if not root.is_dir() or root.resolve() != root:
            return
        cutoff = self.today - timedelta(days=KEEP_DAYS)
        for folder in root.iterdir():
            try:
                stamp = date.fromisoformat(folder.name)
                if stamp >= cutoff or folder.name != stamp.isoformat() or folder.resolve() != folder or not folder.is_dir():
                    continue
                for marker in folder.iterdir():
                    if marker.is_file() and not marker.is_symlink() and marker.stat().st_size == 0:
                        marker.unlink()
                if not any(folder.iterdir()):
                    folder.rmdir()
            except ValueError:
                continue
            except OSError as exc:
                self.log(f"过期尝试记录清理失败：{exc}")

    def reset_today(self) -> int:
        """清除当天的完成记录和尝试占位，返回重置了多少项。"""
        with self.exclusive():
            today = self.today.isoformat()
            state = self._load_state()
            completed = set(state.pop(today, []))
            folder = self.attempts / today
            if not folder.is_dir():
                if completed:
                    write_json(self.state_path, state)
                return len(completed)
            # 先把占位目录移走；状态写失败时放回原处。
            with TemporaryDirectory(prefix=".reset-", dir=folder.parent) as temporary:
                staged = Path(temporary) / today
                folder.rename(staged)
                try:
                    attempted = {marker.name for marker in staged.iterdir()}
                    if completed:
                        write_json(self.state_path, state)
                except Exception:
                    staged.rename(folder)
                    raise
            return len(completed | attempted)
