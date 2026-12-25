"""Check a single finished run against the acceptance configuration and its journal."""
import argparse
import json
import math
import sys
from datetime import date, datetime
from pathlib import Path


IDS = (
    "launch signin dismiss_popups mail guild_daily resonance_refresh free_gift "
    "familiar_love axis_garden expeditions stamina_farm bonus_double_stamina "
    "presence weekly_rewards stamina_farm_after_presence daily_rewards "
    "stamina_farm_after_presence_2 festival_event"
).split()
FARMS = {10: ([9], "auto", 30), 14: ([12, 13], False, 0), 16: ([15], False, 0)}
ACTION_ARITY = {"launch_game": 0, "key": 1, "tap": 2, "swipe": 5}
STEP_FIELDS = ("step_path", "step_index", "step_type", "flow")
FINISHED = {"success", "failed", "skipped", "cancelled"}
NOT_RUN = {"disabled", "completed", "outside_schedule", "attempted", "not_selected",
           "not_started", "stopped_after_error"}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def stamp(value):
    require(isinstance(value, str) and "T" in value, f"时间格式错误 {value}")
    return datetime.fromisoformat(value)


def check_farm(row, rows):
    i = row["task_index"]
    before, first, limit = FARMS[i]
    require(row["flow"] == "stamina_farm" and "result" in row, "刷本流程或结果缺失")
    opts = row["config"]
    require(type(opts["max_runs"]) is int and opts["max_runs"] == limit and
            type(opts["first_clear"]) is type(first) and opts["first_clear"] == first, f"刷本参数错误 {i}")
    combat = opts["combat"]
    require([combat[k] for k in ("mode", "hold_ms", "movement_ms", "max_cycles")] ==
            ["buttons", 900, 6500, 30], f"战斗参数错误 {i}")
    order = row["execution_order"]
    require((order["plan_index"], order["previous_task_id"], order["next_task_id"]) ==
            (i, IDS[i - 1], IDS[i + 1]), f"刷本顺序错误 {i}")
    pre = row["precondition"]
    require(pre["task_ids"] == [IDS[p] for p in before], f"刷本前置任务错误 {i}")
    for p in before:
        if IDS[p] in rows:
            require(pre["statuses"][IDS[p]] == rows[IDS[p]]["status"], f"前置状态错误 {i}")


def check_plan(run, exit_code):
    status = run["status"]
    require(status in {"success", "partial", "failed", "cancelled", "nothing_to_do"}, "运行未完成或终态无效")
    require(not run.get("log_errors"), "日志写入发生故障")
    require(run["entrypoint"] in {"-o", "gui"} and type(run["force"]) is bool, "入口或强制策略无效")
    date.fromisoformat(run["execution_day"])
    require(stamp(run["started_at"]) <= stamp(run["finished_at"]), "结束早于开始")
    if run["entrypoint"] == "-o":
        require(exit_code == int(status not in ("success", "nothing_to_do")), "无人值守退出码不匹配")
    tasks, skipped = run["tasks"], run["not_run"]
    require(isinstance(tasks, list) and isinstance(skipped, list), "任务记录必须为数组")
    all_rows = tasks + skipped
    rows = {r["task_id"]: r for r in all_rows}
    require(len(rows) == len(all_rows), "重复任务")
    planned = run["planned_task_ids"]
    selected = set(run["selected_task_ids"])
    require(planned == IDS, "运行计划与原配置的任务顺序不一致")
    if run["mode"] == "daily":
        require(set(rows) == set(IDS) and not selected, "日常计划与 18 项配置不一致")
    else:
        require(run["mode"] == "selected" and selected and selected <= set(rows) <= set(planned),
                "指定任务范围错误")
        require(all((r["task_id"] in selected) == (r["status"] != "not_selected") for r in all_rows),
                "指定任务与执行记录不一致")
    for group, allowed in ((tasks, FINISHED), (skipped, NOT_RUN)):
        last = -1
        for row in group:
            i = row["task_index"]
            require(type(i) is int and last < i < len(planned) and planned[i] == row["task_id"]
                    and row.get("id", row["task_id"]) == row["task_id"],
                    f"任务索引或顺序错误 {i}")
            last = i
            require(row["status"] in allowed, f"任务状态无效 {i}")
            if row["task_id"] in (IDS[10], IDS[14], IDS[16]):
                require(i in FARMS, f"刷本实例索引错误 {i}")
                check_farm(row, rows)
            if group is skipped:
                require(row.get("reason") and row["event_ids"] == [], f"未执行项原因或引用错误 {i}")
            else:
                require(row["event_ids"] and stamp(run["started_at"]) <= stamp(row["started_at"])
                        <= stamp(row["finished_at"]) <= stamp(run["finished_at"]), f"任务时间或引用错误 {i}")
    if status == "nothing_to_do":
        require(not tasks and all(r["status"] not in {"not_started", "stopped_after_error"} for r in skipped),
                "空运行含执行记录或中断")
    failed = "setup_error" in run or "cleanup_error" in run or any(t["status"] == "failed" for t in tasks)
    if status == "success":
        require(not failed and not run.get("cancelled") and all(t["status"] != "cancelled" for t in tasks),
                "成功运行含失败或停止")
    if status == "failed":
        require(failed, "失败运行缺少失败原因")
    if status == "cancelled":
        require(run.get("cancelled") is True, "缺少停止标记")


def step_identity(event):
    return {key: event[key] for key in STEP_FIELDS if key in event}


def check_action(event, step, n):
    action = event["action"]
    kind, args = action["kind"], action.get("arguments")
    require(event["outcome"] == "submitted" and kind in ACTION_ARITY and isinstance(args, list)
            and len(args) == ACTION_ARITY[kind] and all(type(v) is int and v >= 0 for v in args),
            f"动作类型、参数或提交结果错误 {n}")
    if step:
        require(step_identity(event) == step and type(event["step_index"]) is int, f"动作归属错误 {n}")
        expected = step["step_type"]
        require(expected == "game_flow" or kind == ("tap" if expected == "tap_image" else expected),
                f"动作与步骤类型不一致 {n}")


def check_events(run, events, metrics):
    require(len(events) >= 2 and events[0]["event"] == "run_started"
            and events[-1]["event"] == "run_finished", "缺少首尾事件")
    require(events[-1]["status"] == run["status"] and not events[-1].get("log_errors"), "结束事件不匹配")
    for key in ("mode", "entrypoint", "force", "execution_day"):
        require(events[0][key] == run[key], f"启动事件 {key} 不一致")
    last = stamp(run["started_at"])
    current = step = None
    count = total_actions = 0
    seen, recoveries = set(), []
    for n, event in enumerate(events, 1):
        name, ref = event["event"], event["event_id"]
        require(event["run_id"] == run["run_id"] and ref == f"{run['run_id']}:{n}" and ref not in seen,
                f"第 {n} 行运行编号或事件引用不一致")
        seen.add(ref)
        require(stamp(event["timestamp"]) >= last, f"第 {n} 行时间倒序")
        last = stamp(event["timestamp"])
        if name in ("run_started", "run_finished"):
            require(n in (1, len(events)), f"重复运行事件 {n}")
        if name == "recovery_started":
            recoveries.append((event["kind"], event["attempt"]))
        if name == "recovery_finished":
            require(recoveries and recoveries.pop() == (event["kind"], event["attempt"])
                    and type(event["success"]) is bool, "恢复记录不配对")
        if name == "task_started":
            require(current is None and count < len(run["tasks"]), f"多余任务事件 {n}")
            current = run["tasks"][count]
            step, refs, actions, top = None, [], 0, -1
            first_flow = True
            count += 1
        if name == "action_submitted":
            require(step or recoveries, f"动作缺少步骤或恢复记录 {n}")
            check_action(event, step, n)
            total_actions += 1
        if current is None:
            require(name not in ("step_started", "task_finished") and "task_id" not in event
                    and "task_index" not in event and "step_index" not in event, f"任务外事件错误 {n}")
            continue
        require(event["task_id"] == current["task_id"] and type(event["task_index"]) is int
                and event["task_index"] == current["task_index"],
                f"任务事件身份错误 {n}")
        refs.append(ref)
        if name == "step_started":
            path = event["step_path"]
            require(isinstance(path, list) and path and type(path[0]) is type(path[-1]) is int
                    and type(event["step_index"]) is int and path[-1] == event["step_index"]
                    and path[-1] >= 0 and event["step_type"], f"步骤索引错误 {n}")
            is_flow = event["step_type"] == "game_flow"
            require(bool(event.get("flow")) == is_flow, f"步骤类型与流程不一致 {n}")
            if len(path) == 1:
                require(path[0] == top + 1, f"步骤顺序错误 {n}")
                top = path[0]
                if is_flow and first_flow:
                    require(event["flow"] == current["flow"], f"步骤与任务流程不一致 {n}")
                    first_flow = False
            require(path[0] == top, f"嵌套步骤错误 {n}")
            step = step_identity(event)
        elif name == "action_submitted":
            actions += 1
        elif name == "task_finished":
            require(event["status"] == current["status"] and event["result"] == current["result"],
                    f"任务终态不匹配 {n}")
            require(refs == current["event_ids"] and actions == current["action_count"], f"事件引用或动作次数错误 {n}")
            require(step == current.get("last_step"), f"最后步骤错误 {n}")
            current = step = None
    require(not recoveries and current is None and count == len(run["tasks"]), "恢复或任务事件不完整")
    require(last >= stamp(run["finished_at"]), "结束事件时间无效")
    if run["status"] == "nothing_to_do":
        require(len(events) == 2, "空运行含额外事件")
    require(metrics.get("actions", 0) == total_actions, "metrics.json 动作总数错误")
    for kind, event_name in (("ocr", "ocr_completed"), ("screenshot", "observation_completed"),
                             ("adb_completed", "adb_completed"), ("page_observed", "page_observed")):
        actual = sum(e["event"] == event_name and (kind != "screenshot" or e.get("kind") == kind)
                     for e in events)
        require(metrics.get(kind + "_calls", 0) == actual, f"metrics.json {kind} 次数不一致")


def check_artifacts(root, run, events):
    saved = [e for e in events if e["event"] == "observation_completed" and e.get("kind") == "screenshot_saved"]
    names = [e["artifact"] for e in saved]
    require(names == run["artifacts"] and len(set(names)) == len(names), "截图清单与保存事件不匹配")
    for name in names:
        path = (root / name).resolve()
        require(name == f"screenshots/{path.name}" and path.is_relative_to(root.resolve())
                and path.is_file() and path.stat().st_size > 0, f"截图路径无效、文件缺失或为空 {name}")
    owners = {e["artifact"]: e.get("task_id") for e in saved}
    for row in run["tasks"]:
        evidence = (row.get("details") or {}).get("expedition_dispatch", {})
        for item, key in ((row, "screenshot"), (evidence, "list_screenshot"), (evidence, "team_screenshot")):
            if key in item:
                require(owners.get(item[key]) == row["task_id"], f"任务截图引用错误 {row['task_id']} {key}")
    attention = run.get("attention_required", {})
    if "screenshot" in attention:
        require(any(t.get("screenshot") == attention["screenshot"] for t in run["tasks"]), "提醒截图引用错误")


def validate(run_directory, exit_code):
    root = Path(run_directory)
    path = root / "run.json"
    try:
        run = json.loads(path.read_text(encoding="utf-8-sig"))
        require(run["run_id"] == root.name, "目录名与 run_id 不一致")
        check_plan(run, exit_code)
        path = root / "metrics.json"
        metrics = json.loads(path.read_text(encoding="utf-8-sig"))
        require(isinstance(metrics, dict) and metrics == run.get("metrics", {}), "指标与运行报告不一致")
        for key, value in metrics.items():
            numbers = value.values() if key == "task_seconds" else [value]
            require(all(type(v) in (int, float) and math.isfinite(v) and v >= 0 for v in numbers),
                    f"指标无效 {key}")
        if "task_seconds" in metrics:
            require(metrics["task_seconds"] == {t["task_id"]: t["duration_seconds"] for t in run["tasks"]},
                    "任务耗时错误")
        path = root / "events.jsonl"
        events = [json.loads(line) for line in path.read_text(encoding="utf-8-sig").splitlines()]
        check_events(run, events, metrics)
        path = root / "run.json"
        check_artifacts(root, run, events)
    except (OSError, ValueError, IndexError, KeyError, TypeError, AttributeError, OverflowError) as exc:
        return f"{path} {exc}"
    return None


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--run", required=True)
    parser.add_argument("--exit-code", required=True, type=int)
    args = parser.parse_args()
    error = validate(args.run, args.exit_code)
    if error:
        print(error, file=sys.stderr)
        raise SystemExit(1)
    print(f"通过 {args.run}")
