import json
from datetime import datetime
from pathlib import Path

from tiara.core.clock import execution_day
from tiara.core.models import RUN_STATUSES


def write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    try:
        temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def report_day(report, runtime):
    if report.get("execution_day"):
        return report["execution_day"]
    # Legacy reports have no execution_day. The reset can be after midnight.
    try:
        started = datetime.fromisoformat(report.get("started_at") or report["finished_at"])
    except (ValueError, TypeError, KeyError):
        return None
    return str(execution_day(runtime, started))


def report_files(run_dir):
    for path in sorted(Path(run_dir).glob("run_*.json"), reverse=True):
        try:
            report = read_json(path)
        except (OSError, ValueError, RecursionError):
            continue
        if (
            isinstance(report, dict)
            and report.get("status") in ("success", "partial", "failed", "cancelled")
            and isinstance(report.get("finished_at"), str)
            and all(isinstance(rows, list) and all(
                isinstance(row, dict) and isinstance(row.get("status"), str)
                and any(isinstance(row.get(key), str) and row[key] for key in ("name", "id", "task_id"))
                for row in rows
            ) for rows in (report.get("tasks"), report.get("not_run", [])))
        ):
            yield path, report


def legacy_report(run):
    """The flat summary lives two levels above the detailed report."""
    if not run["artifacts"]:
        return run
    paths = {name: f"runs/{run['run_id']}/{name}" for name in run["artifacts"]}

    def rebase(value):
        if isinstance(value, dict):
            return {key: rebase(item) for key, item in value.items()}
        if isinstance(value, list):
            return [rebase(item) for item in value]
        if isinstance(value, str):
            return paths.get(value, value)
        return value

    return rebase(run)


def validate_status(status):
    if status not in RUN_STATUSES:
        raise ValueError(f"未知运行状态 {status}")
    return status


def task_rows(run):
    return sorted(
        list(run.get("tasks") or []) + list(run.get("not_run") or []),
        key=lambda row: int(row["task_index"]),
    )


PREDECESSORS = {
    "stamina_farm": ["expeditions"],
    "stamina_farm_after_presence": ["presence", "weekly_rewards"],
    "stamina_farm_after_presence_2": ["daily_rewards"],
}


def describe_farm(row, task, ids, statuses):
    if task.task_id not in PREDECESSORS:
        return
    step = next((s for s in task.steps if s.get("flow") == "stamina_farm"), {})
    options = step.get("options", {})
    combat = {"mode": "move_shoot", "hold_ms": 900, "movement_ms": 6500, "max_cycles": 24,
              **options.get("combat", {})}
    previous = PREDECESSORS[task.task_id]
    i = task.task_index
    row.update(
        flow="stamina_farm", config={"first_clear": "auto", "max_runs": 20, **options, "combat": combat},
        precondition={"task_ids": previous, "statuses": {k: statuses.get(k) for k in previous}},
        execution_order={"plan_index": i, "previous_task_id": ids[i - 1] if i else None,
                         "next_task_id": ids[i + 1] if i + 1 < len(ids) else None},
    )


def summary(status, message, details):
    if status == "success":
        if farm := details.get("stamina_farm"):
            reason = (f"普通体力 {farm['final_stamina']} 不足 {farm['min_stamina']}"
                      if farm["stop_reason"] == "stamina_below_minimum" else "达到配置次数上限")
            bonus = f"BONUS 完成 {farm['runs']} 次" if farm["runs"] else "BONUS 0 次"
            message = f"{bonus}；{reason}"
        if extra := details.get("bonus_double_stamina"):
            message = "额外 BONUS 已完成 1 次"
            if extra.get("double_spent"):
                message += f"；兑换 {extra['double_spent']} 双倍体力，补充 {extra['restored_stamina']} 体力"
            return message
        if quick := details.get("quick_battle"):
            return f"快捷战斗完成 {quick['battles']} 场（确认 {quick['operations']} 次）；剩余免费次数 {quick['remaining_free']}"
        if popups := details.get("dismiss_login_popups"):
            return popups["message"]
    if stages := details.get("settled_stages"):
        return f"普通关卡 {'、'.join(stages)} 已结算；{message}"
    if expedition := details.get("expeditions"):
        count = f"已领取 {expedition['claimed']} 份探险奖励，已派遣 {expedition['dispatched']} 队"
        return count if status == "success" else f"{message}（{count}）"
    return message
