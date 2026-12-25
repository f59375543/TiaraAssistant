import errno
import threading
import time
from contextlib import ExitStack, contextmanager
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from tiara import timings
from tiara.config import execution_day, schedule_matches
from tiara.core.errors import Cancelled, DayChanged, EquipmentFull, NavigationError, RunBusyError, SkipTask
from tiara.core.events import Event
from tiara.core.models import TaskPlan
from tiara.device.adb import AdbDevice, AdbInputDenied, AdbTransportError
from tiara.device.interface import Device
from tiara.recognition.geometry import scale_logical_point, scale_ratio_point
from tiara.recognition.ocr import set_legacy_upscale
from tiara.recognition.vision import VisionError, find_image, template_path
from tiara.resources import resolve_root
from .logging import RunLog
from .reports import describe_farm, legacy_report, report_day, report_files, summary
from .state import StateStore
from .steps import StepExecutor


# Only these adjacent tasks start by navigating from the previous task's final page.
_PAGE_HANDOFFS = {
    ("claim_mail", "claim_guild_daily"),
    ("claim_guild_daily", "refresh_resonance"),
    ("refresh_resonance", "free_gift"),
    ("quick_battle", "quick_battle"),
    ("quick_battle", "expeditions"),
    ("expeditions", "stamina_farm"),
    ("expeditions", "claim_presence"),
    ("claim_presence", "claim_weekly"),
    ("claim_presence", "stamina_farm"),
    ("claim_weekly", "stamina_farm"),
}


def _independent(steps):
    return all(s["type"] in ("sleep", "screenshot")
               or (s["type"] == "repeat" and _independent(s["steps"])) for s in steps)


def _redundant_daily_check(task, result, day):
    if (len(task.steps) != 1 or result["mode"] != "daily"
            or result["force"] or result["execution_day"] != str(day)):
        return None
    flow = task.steps[0].get("flow")
    recent = result["tasks"][-3:]
    if task.task_id == flow == "bonus_double_stamina":
        # 只沿用紧邻刷本的低余额。差一点就能开战时仍重新检查，以免错过自然恢复。
        match recent:
            case [*_, {"id": "stamina_farm", "flow": "stamina_farm", "status": "success" | "skipped",
                       "result": {"low_stamina": balance} as details}] if "steps" not in details and balance < 49:
                return f"刚确认普通体力 {balance} 不足 50，已跳过额外 BONUS"
        return None
    if (task.task_id == "stamina_farm_after_presence_2" and task.frequency == "every_run"
            and flow == "stamina_farm" and task.steps[0].get("options", {}).get("first_clear") is False):
        # 仅当中间的重复领取连步骤都没启动时，余额才仍是上一项的双帧读数。
        match recent[-2:]:
            case [{"id": "stamina_farm_after_presence", "flow": "stamina_farm", "status": "skipped",
                   "config": {"first_clear": False}, "result": {"low_stamina": balance} as details},
                  {"id": "daily_rewards", "flow": "claim_presence", "status": "skipped",
                   "action_count": 0} as reward] if "last_step" not in reward and len(details) == 1 and balance < 49:
                return f"刚确认普通体力 {balance} 不足 50，未再次领取奖励，跳过重复刷取"
        return None
    if task.task_id != "daily_rewards" or task.frequency != "every_run" or flow != "claim_presence":
        return None
    match recent:
        case [presence, {"id": "weekly_rewards", "flow": "claim_weekly", "status": "skipped", "result": None,
                         "last_page": {"page": "每周", "visible": True}}, farm]:
            recent = [presence, farm]
    match recent[-2:]:
        case [{"id": "presence", "flow": "claim_presence", "status": "skipped", "result": None},
              {"id": "stamina_farm_after_presence", "flow": "stamina_farm", "status": "skipped",
               "config": {"first_clear": False}, "result": {"low_stamina": _} as details}] if len(details) == 1:
            return "刚检查过存在感奖励，体力不足未开战，跳过重复领取"
    return None


class ExecutionRunner:
    def __init__(self, config, base, *, device: Device | None = None, log=print, sleep=None,
                 cancel=None, now=None, entrypoint="gui", on_event=None):
        self.config = config
        self.base = Path(base).resolve()
        self.log = log
        self.on_event = on_event
        self.entrypoint = entrypoint
        self.cancel = cancel or threading.Event()
        self._sleep = sleep or self.cancel.wait
        self._clock = now or datetime.now
        self._device = device
        if device is not None:
            device.cancel = self.cancel
        self._screen_size = None
        self.templates = resolve_root(self.base, config["runtime"].get("template_dir", "templates"))
        self.run_dir = resolve_root(self.base, config["runtime"].get("run_dir", "logs"))
        self.state = StateStore(self.base, log)
        self.details = {}
        self.last_decision_frame = None
        self.home_confirmed = False
        self.navigation_page = self.entry_page = None
        self.entry_after_claim = False
        self._action_day = self._action_task = None
        self._journal = self._row = self._step_info = None
        self._executor = StepExecutor(self)

    @property
    def device(self):
        if self._device is None:
            self._device = AdbDevice(self.config["emulator"])
            self._device.cancel = self.cancel
        return self._device

    @property
    def today(self):
        return execution_day(self.config["runtime"], self._clock())

    def _plans(self):
        return [TaskPlan.from_config(i, t) for i, t in enumerate(self.config["tasks"])]

    def preview(self, task_ids=None, force=False):
        today = self.today
        plans = self._plans()
        ids = [task.task_id for task in plans]
        if task_ids is not None:
            if not task_ids:
                raise RuntimeError("未选择任何任务")
            unknown = set(task_ids) - set(ids)
            if unknown:
                raise RuntimeError("未知任务 ID: " + "、".join(sorted(unknown)))
        done = set(self.state.load().get(today.isoformat(), []))
        rows = []
        statuses = {}
        for task in plans:
            key = task.task_id
            daily = task.frequency != "every_run"
            if task_ids and key not in task_ids:
                status, reason = "not_selected", "本次只运行指定任务"
            elif not task.enabled and not task_ids:
                status, reason = "disabled", "未启用"
            elif not force and not schedule_matches(task.schedule, today):
                status, reason = "outside_schedule", "今天不在执行日期内"
            elif daily and key in done:
                status, reason = "completed", "今天已完成，自动跳过"
            elif daily and self._attempt_path(key, today).exists():
                status, reason = "attempted", "今天已尝试，未确认完成；重置后可重试"
            else:
                status, reason = "pending", "待执行" if daily else "每次运行"
            row = dict(id=key, task_id=key, task_index=task.task_index, name=task.name,
                       status=status, reason=reason, result=None, event_ids=[])
            describe_farm(row, task, ids, statuses)
            rows.append(row)
            statuses[key] = status
        return rows

    @contextmanager
    def exclusive(self):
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

    def _emit(self, event_name, **data):
        if self._journal is None:
            return
        self._sequence += 1
        event_id = f"{self._journal.run_id}:{self._sequence}"
        row = self._row or {}
        info = self._step_info or {}
        if self._row is not None:
            row["event_ids"].append(event_id)
            if event_name == "page_observed":
                row["last_page"] = dict(data)
        if event_name == "action_submitted":
            self._metrics["actions"] += 1
            if self._row is not None:
                row["action_count"] += 1
        if event_name in ("adb_completed", "page_observed"):
            self._metrics[event_name + "_calls"] += 1
            self._metrics[event_name + "_ms"] += data.get("duration_ms", 0)
        fields = {"event_id": event_id, "level": "error" if event_name == "exception" else "info", **info, **data}
        event = Event(self._journal.run_id, event_name, self._clock(), row.get("task_id"), row.get("task_index"),
                      fields.pop("step_index", None), fields)
        self._journal.emit(event)
        if self.on_event:
            try:
                self.on_event(event.as_dict())
            except Exception as exc:
                self._journal.failed("GUI", exc)

    @contextmanager
    def step_scope(self, step, path):
        parent = self._step_info
        info = {"step_index": path[-1], "step_path": list(path), "step_type": step["type"]}
        if "flow" in step:
            info["flow"] = step["flow"]
        self._step_info = info
        if self._row is not None:
            self._row["last_step"] = info
        self._emit("step_started")
        try:
            yield
        finally:
            self._step_info = parent

    def _exception(self, exc):
        self._emit("exception", error_type=type(exc).__name__, message=str(exc),
                   **(self._row or {}).get("last_step", {}))

    def run(self, *, task_ids=None, force=False):
        with self.exclusive(), timings.observe(self._emit):
            try:
                return self._run(task_ids, force)
            finally:
                self._journal = self._row = self._step_info = None
                self._action_day = self._action_task = None

    def _run(self, task_ids, force):
        started = self._clock()
        run_id = f"{started:%Y%m%d_%H%M%S_%f}_{uuid4().hex[:12]}"
        self._journal = journal = RunLog(self.run_dir / "runs" / run_id, run_id, self.log)
        self._sequence = 0
        self._metrics = {"actions": 0, "adb_completed_calls": 0, "adb_completed_ms": 0,
                         "page_observed_calls": 0, "page_observed_ms": 0}
        self._artifacts = []
        self.last_decision_frame = None
        self.home_confirmed = False
        self.navigation_page = self.entry_page = None
        timings.reset()
        plans = self._plans()
        ids = [t.task_id for t in plans]
        metadata = dict(mode="selected" if task_ids else "daily", entrypoint=self.entrypoint, force=force,
                        execution_day=str(execution_day(self.config["runtime"], started)))
        result = dict(schema_version=1, run_id=run_id, started_at=started.isoformat(timespec="milliseconds"),
                      finished_at=None, status="running", planned_task_ids=ids, selected_task_ids=list(task_ids or []),
                      tasks=[], not_run=[], artifacts=self._artifacts, log_errors=journal.errors, **metadata)
        journal.write_run(result)
        self._emit("run_started", **metadata)
        rows = self.preview(task_ids, force)
        self._prune_attempts()
        pending = [plans[r["task_index"]] for r in rows if r["status"] == "pending"]
        self.log(f"本次待执行 {len(pending)} 项")
        if pending:
            set_legacy_upscale(self.config["runtime"].get("ocr_legacy_upscale", False))
            self._execute_plan(result, rows, pending)
            failed = ("setup_error" in result or "cleanup_error" in result
                      or any(r["status"] == "failed" for r in result["tasks"]))
            result["status"] = "cancelled" if result.get("cancelled") else "failed" if failed else "success"
            result["timing"] = timings.snapshot()
        else:
            result["status"] = "nothing_to_do"
        for row in rows:
            if row["status"] == "pending":
                reason = "运行已停止" if result.get("cancelled") else "设备准备失败"
                row.update(status="not_started", reason=reason + "，本项尚未开始")
        statuses = {r["id"]: r["status"] for r in rows}
        for row, task in zip(rows, plans):
            if not row["event_ids"]:
                describe_farm(row, task, ids, statuses)
                result["not_run"].append(row)
        finished = self._clock()
        result["finished_at"] = finished.isoformat(timespec="milliseconds")
        result["metrics"] = {**self._metrics, **timings.snapshot(),
                             "task_seconds": {r["id"]: r["duration_seconds"] for r in result["tasks"]}}
        journal.write(journal.metrics_path, result["metrics"])
        if pending:
            journal.write(self.run_dir / f"run_{finished:%Y%m%d_%H%M%S_%f}_{run_id[-12:]}.json", legacy_report(result))
        self._emit("run_finished", status=result["status"], log_errors=len(journal.errors))
        journal.write_run(result)
        return result

    def _execute_plan(self, result, rows, pending):
        started_emulator = False
        try:
            self._check_cancel()
            self._emit("device_connecting")
            try:
                self.device.connect()
            except AdbTransportError:
                if not self.device.emulator_path:
                    raise
                started_emulator = True
                self._emit("recovery_started", kind="emulator", attempt=1)
                ready = False
                try:
                    self.device.start_emulator()
                    self.device.wait_until_ready()
                    ready = True
                finally:
                    self._emit("recovery_finished", kind="emulator", attempt=1, success=ready)
            if not self.device.installed():
                raise RuntimeError(f"游戏未安装: {self.device.package}")
            self._screen_size = self.device.size()
            result["device"] = dict(serial=self.device.serial, package=self.device.package,
                                    screen_size=list(self._screen_size))
            self._emit("device_ready", **result["device"])
            self._journal.write_run(result)
            self._dispatch(result, rows, pending)
        except Cancelled as exc:
            result["cancelled"] = True
            self._exception(exc)
        except Exception as exc:
            result["setup_error"] = str(exc)
            self._exception(exc)
            self.log(f"连接或启动失败: {exc}")
        finally:
            if started_emulator and (self.cancel.is_set() or self.config["emulator"].get("stop_after_run")):
                try:
                    self.device.stop_emulator()
                except Exception as exc:
                    result["cleanup_error"] = str(exc)
                    self._exception(exc)

    def _dispatch(self, result, rows, pending):
        blocked = stop = None
        for index, task in enumerate(pending):
            row = rows[task.task_index]
            if stop:
                row.update(status="stopped_after_error", reason=stop)
                continue
            self._check_cancel()
            if blocked and not _independent(task.steps):
                row.update(status="stopped_after_error", reason=blocked)
                continue
            day = self.today
            if not result["force"] and not schedule_matches(task.schedule, day):
                row.update(status="outside_schedule", reason="任务日已变化")
                continue
            if task.frequency == "once_per_day":
                if not self._claim_attempt(task.task_id, day):
                    row.update(status="attempted", reason="今天已执行，自动跳过")
                    continue
                self._action_day, self._action_task = day, task.task_id
            describe_farm(row, task, result["planned_task_ids"], {r["id"]: r["status"] for r in rows})
            blocker = self._run_task(result, task, row, day)
            result["tasks"].append(row)
            self._journal.write_run(result)
            if row["status"] == "cancelled":
                break
            if row["status"] != "failed":
                continue
            if result.get("attention_required"):
                stop = result["attention_required"]["message"]
            elif task.required:
                stop = "前置任务失败，无法继续"
            elif self.config["runtime"].get("stop_on_error"):
                stop = "前项失败，已按配置停止"
            elif blocker is not None:
                recoverable = isinstance(blocker, NavigationError) and not isinstance(blocker, DayChanged)
                if (recoverable and any(not _independent(t.steps) for t in pending[index + 1:])
                        and self._recover_navigation(result, task.task_id)):
                    blocked = None
                else:
                    blocked = result.get("attention_required", {}).get("message", "导航未恢复，后续界面任务保留待办")

    def _run_task(self, result, task, row, day):
        self._row = row
        self.details = {}
        started = time.monotonic()
        row.pop("reason")
        row.update(started_at=self._clock().isoformat(timespec="milliseconds"), action_count=0,
                   flow=next((s["flow"] for s in task.steps if s["type"] == "game_flow"), row.get("flow")))
        # A new screenshot or any input invalidates last_decision_frame. Never carry it past a task.
        page, self.navigation_page = self.navigation_page, None
        self.entry_page = None
        self.entry_after_claim = False
        if (page and page[0] is self.last_decision_frame and result["mode"] == "daily"
                and not result["force"] and result["execution_day"] == str(day) and len(task.steps) == 1
                and result["tasks"] and result["tasks"][-1]["status"] in ("success", "skipped")
                and (result["tasks"][-1]["flow"], row["flow"]) in _PAGE_HANDOFFS):
            self.entry_page = page
            previous = result["tasks"][-1]
            self.entry_after_claim = (
                previous["flow"] in ("claim_presence", "claim_weekly") and previous["status"] == "success"
                or previous["flow"] == "expeditions" and bool(previous["result"]["expeditions"]["claimed"])
            )
        self.last_decision_frame = None
        self._emit("task_started", task_name=task.name)
        self.log(f"开始: {task.name}")
        blocker = skip_frame = None
        try:
            if reason := _redundant_daily_check(task, result, day):
                raise SkipTask(reason)
            if len(task.steps) > 1:
                self.details["steps"] = {"completed": 0, "total": len(task.steps)}
            self._executor.run(task.steps)
            self._check_cancel()
            self._mark_done(task.task_id, day)
            status, message = "success", "完成"
        except Cancelled as exc:
            result["cancelled"] = True
            status, message = "cancelled", "执行中已停止，未确认完成"
            self._exception(exc)
        except SkipTask as exc:
            status, message, skip_frame = "skipped", str(exc), exc.decision_frame
        except Exception as exc:
            status, message = "failed", str(exc)
            self._exception(exc)
            if isinstance(exc, EquipmentFull):
                result["attention_required"] = {"code": "equipment_full", "message": message}
            if isinstance(exc, (NavigationError, AdbInputDenied)):
                blocker = exc
        finally:
            self._action_task = self._action_day = None
        if status == "failed" or skip_frame is not None:
            frame = self.last_decision_frame if status == "failed" else skip_frame
            try:
                suffix = "_error" if status == "failed" else "_skipped"
                path = self._save_screenshot(task.task_id + suffix, frame)
                row.update(screenshot=self.artifact_path(path),
                           screenshot_source="decision" if frame is not None else "after_error")
                if result.get("attention_required") and status == "failed":
                    result["attention_required"]["screenshot"] = row["screenshot"]
            except Exception as exc:
                self.log(f"任务截图保存失败: {exc}")
                self._exception(exc)
        if self.details:
            row["details"] = row["result"] = self.details.copy()
        row.update(status=status, message=summary(status, message, self.details),
                   finished_at=self._clock().isoformat(timespec="milliseconds"),
                   duration_seconds=round(time.monotonic() - started, 3))
        self.log(f"{task.name}: {status} {row['message']}")
        self._emit("task_finished", status=status, result=row["result"], message=row["message"])
        self._row = None
        return blocker

    def _recover_navigation(self, result, cause):
        from tiara.tasks.navigation import Navigation
        recovered = False
        self._emit("recovery_started", kind="navigation", attempt=1, after_task=cause)
        try:
            Navigation(self)._home()
            recovered = True
        except Cancelled:
            raise
        except Exception as exc:
            if isinstance(exc, EquipmentFull):
                result["attention_required"] = {"code": "equipment_full", "message": str(exc)}
            self._exception(exc)
        finally:
            self._emit("recovery_finished", kind="navigation", attempt=1, success=recovered, after_task=cause)
        return recovered

    def _check_cancel(self):
        if self.cancel.is_set():
            raise Cancelled()

    check_cancel = _check_cancel

    def sleep(self, seconds):
        self._check_cancel()
        started = time.monotonic()
        self._sleep(max(0, seconds))
        self._emit("wait_completed", seconds=seconds, duration_ms=round((time.monotonic() - started) * 1000, 3),
                   cancelled=self.cancel.is_set())
        self._check_cancel()

    def _size(self):
        if self._screen_size is None:
            self._screen_size = self.device.size()
        return self._screen_size

    def check_action_day(self):
        self._check_cancel()
        if self._action_day and self._action_day != self.today:
            raise DayChanged("任务日已刷新，已停止继续输入，请重新查看任务计划")
        self.last_decision_frame = None

    def _input(self, action, *args):
        self.check_action_day()
        self.home_confirmed = False
        start = time.monotonic()
        submitted = False
        try:
            action(*args)
            submitted = True
        finally:
            finished = self.today if self._action_day else None
            if submitted:
                self._emit("action_submitted", action={"kind": getattr(action, "__name__", type(action).__name__),
                                                        "arguments": list(args)},
                           outcome="submitted", duration_ms=round((time.monotonic() - start) * 1000, 3))
            if self._action_day and self._action_task and finished != self._action_day:
                self._claim_attempt(self._action_task, finished)
                self.details["day_change"] = {"started_day": str(self._action_day), "finished_day": str(finished)}
                raise DayChanged("输入提交期间任务日已刷新，已保留当日尝试记录以避免重复提交")

    def launch_game(self):
        self._input(self.device.launch_game)

    def tap(self, x, y, wait=0):
        self._input(self.device.tap, *scale_logical_point(x, y, *self._size()))
        self.sleep(wait)

    def swipe(self, x1, y1, x2, y2, duration_ms=450, wait=0):
        size = self._size()
        self._input(self.device.swipe, *scale_logical_point(x1, y1, *size),
                    *scale_logical_point(x2, y2, *size), duration_ms)
        self.sleep(wait)

    def tap_ratio(self, x, y):
        self._input(self.device.tap, *scale_ratio_point(x, y, *self._size()))

    def swipe_ratio(self, x1, y1, x2, y2, duration_ms):
        size = self._size()
        self._input(self.device.swipe, *scale_ratio_point(x1, y1, *size),
                    *scale_ratio_point(x2, y2, *size), duration_ms)

    def key(self, code, wait=0):
        self._input(self.device.key, code)
        self.sleep(wait)

    def run_flow(self, step):
        from tiara.tasks.flows import run_flow
        details = run_flow(self, step)
        if details is not None:
            self.details[step["flow"]] = details

    def wait_image(self, step):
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
            self.last_decision_frame = self.device.screen()
            found = find_image(self.last_decision_frame, self.templates, step["image"],
                               region=tuple(step.get("region", [0, 0, 1, 1])),
                               threshold=float(step.get("threshold", 0.88)))
            self._emit("template_matched", template=step["image"], match=found)
            if found or time.monotonic() >= deadline:
                return found
            self.sleep(min(0.6, max(0, deadline - time.monotonic())))

    def tap_image(self, x, y, step, score):
        width, height = self._size()
        x += round(float(step.get("offset_x", 0)) * width)
        y += round(float(step.get("offset_y", 0)) * height)
        self.log(f"找到 {step['image']}，匹配度 {score:.3f}")
        if not (0 <= x < width and 0 <= y < height):
            raise RuntimeError("图像点击偏移超出画面")
        self._input(self.device.tap, x, y)
        self.sleep(float(step.get("wait", 0.5)))

    def artifact_path(self, path):
        root = self._journal.directory if self._journal else self.run_dir
        return path.relative_to(root).as_posix()

    def _save_screenshot(self, name, frame=None):
        safe = "".join(c for c in str(name) if c.isalnum() or c in "_-") or "capture"
        folder = self._journal.directory / "screenshots" if self._journal else self.run_dir
        path = folder / f"{self._clock():%Y%m%d_%H%M%S_%f}_{uuid4().hex[:8]}_{safe}.png"
        try:
            folder.mkdir(parents=True, exist_ok=True)
            if frame is None:
                frame = self.device.screen()
            path.write_bytes(frame if isinstance(frame, bytes) else frame.png)
        except OSError as exc:
            if self._journal:
                self._journal.failed(path, exc)
            raise
        if self._journal:
            artifact = self.artifact_path(path)
            self._artifacts.append(artifact)
            self._emit("observation_completed", kind="screenshot_saved", artifact=artifact)
        return path

    save_screenshot = _save_screenshot

    def _step(self, step):
        self._executor.run_step(step)

    def _load_state(self):
        return self.state.load()

    def _mark_done(self, task_id, day):
        self.state.mark_done(task_id, day, self.today)

    def _attempt_path(self, task_id, day):
        return self.state.attempt_path(task_id, day)

    def _claim_attempt(self, task_id, day):
        return self.state.claim_attempt(task_id, day)

    def _prune_attempts(self):
        self.state.prune_attempts(self.today)

    def reset_today(self, expected_day=None):
        with self.exclusive(), ExitStack() as undo:
            day = self.today
            if expected_day is not None and str(day) != expected_day:
                raise RuntimeError("任务日已变化，请查看最新计划后再重置")
            # Archive only the summaries shown in the UI. Keep diagnostic files in logs/runs.
            for path, report in report_files(self.run_dir):
                if report_day(report, self.config["runtime"]) == str(day):
                    archived = path.rename(path.with_name("reset_" + path.name))
                    undo.callback(archived.rename, path)
            count = self.state.reset(day)
            undo.pop_all()
            return count
