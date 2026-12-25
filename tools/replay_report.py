"""Run identical, device-free inputs in the two portable Python environments."""
import argparse
import copy
import hashlib
import json
import runpy
import shutil
import subprocess
import sys
import tempfile
from contextlib import contextmanager, redirect_stdout
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from unittest.mock import patch


TASK_IDS = (
    "launch signin dismiss_popups mail guild_daily resonance_refresh free_gift "
    "familiar_love axis_garden expeditions stamina_farm bonus_double_stamina "
    "presence weekly_rewards stamina_farm_after_presence daily_rewards "
    "stamina_farm_after_presence_2 festival_event"
).split()
PREVIOUS = {10: [9], 14: [12, 13], 16: [15]}


def read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


class ReplayDevice:
    serial = "offline"
    package = "offline"

    def __init__(self, trace, png=None):
        self.trace = trace
        self.png = png

    def size(self):
        return 1920, 1080

    def installed(self):
        return True

    def screen(self, **kwargs):
        if self.png is None:
            raise AssertionError("Unexpected screen read")
        return self.png

    def tap(self, *args):
        self.trace.append(["tap", *args])

    def swipe(self, *args):
        self.trace.append(["swipe", *args])

    def key(self, code):
        self.trace.append(["key", code])

    def launch_game(self):
        self.trace.append(["launch_game"])

    def connect(self, *, rediscover=True):
        self.trace.append(["connect", rediscover])

    def foreground_package(self):
        self.trace.append(["foreground", self.package])
        return self.package


def images(steps):
    for step in steps:
        if "image" in step:
            yield step["image"]
        for key in ("steps", "then", "else"):
            yield from images(step.get(key, []))


@contextmanager
def virtual_pages(pages, frames, flows, trace):
    from PIL import Image
    from tiara import ocr

    background = Image.new("RGB", (1600, 900))
    card_backgrounds = {}

    def screen(game, **kwargs):
        label = next(frames, None)
        if label is None:
            raise AssertionError("frame sequence exhausted")
        trace.append(["frame", label])
        if label == "disconnect":
            raise flows.battle.AdbTransportError("offline")
        game._after_scroll = None
        if label in ("promo_next", "promo_fade") and label not in card_backgrounds:
            color = 140 if label == "promo_next" else 65
            card_backgrounds[label] = Image.new("RGB", background.size, (color, color, color))
        frame = flows.Frame(image=card_backgrounds.get(label, background))
        frame.label = label
        game.runner.last_decision_frame = frame
        return frame

    def text(frame, region=(0, 0, 1, 1), *, min_score=0.75):
        box = [round(v * n) for v, n in zip(region, (1600, 900, 1600, 900))]
        trace.append(["ocr", box, min_score])
        left, top, right, bottom = box
        return [ocr.Hit(s, 0.99, x, y, 80, 24) for s, x, y in pages[frame.label]
                if left <= x < right and top <= y < bottom and min_score <= 0.99]

    def hud(frame):
        hits = text(frame, (280/1600, 72/900, 500/1600, 140/900), min_score=0.85)
        trace.append(["stamina", ocr.stamina(hits), ocr.double_stamina(hits)])
        return hits

    def asset(game, frame, name, region, threshold=0.94):
        match = None
        if name == "home_active.png" and frame.label == "home":
            match = (820, 102, 1.0)
        elif name == "navigation_close.png" and frame.label.startswith("promo"):
            match = (1290, 210, 1.0)
        elif name == "navigation_announcement_close.png" and frame.label == "announcement":
            match = (1430, 110, 1.0)
        trace.append(["template", name, region, threshold, match is not None])
        return match

    def labels(frame, target=None, *, complete=False):
        trace.append(["stage_labels", target, complete])
        return text(frame, (170/1600, 190/900, 1450/1600, 760/900), min_score=0.3)

    ocr_module = sys.modules[flows.battle.map_page.__module__]
    with patch.object(flows.Navigation, "_screen", screen), \
            patch.object(flows.Navigation, "_asset", asset), patch.object(flows.navigation, "read_text", text), \
            patch.object(ocr_module, "read_text", text), patch.object(flows.battle, "stage_labels", labels), \
            patch.object(flows.battle, "read_stamina_hud", hud):
        yield


def simulate(root, config, task, pages, scenario, sequence, flows, runner_type):
    if task["id"] == "festival_event":
        folder = root / config["runtime"].get("template_dir", "templates")
        return {"status": "disabled" if not task["enabled"] else "enabled",
                "missing": [name for name in images(task["steps"]) if not (folder / name).is_file()]}
    trace, logs, frames = [], [], iter(sequence)
    result = {"status": "success", "trace": trace, "messages": logs}
    with tempfile.TemporaryDirectory() as folder, virtual_pages(pages, frames, flows, trace):
        device = ReplayDevice(trace)
        runner = runner_type(config, folder, device=device, log=logs.append,
                             sleep=lambda seconds: trace.append(["wait", seconds]))
        # Compare the selected evidence frames independently of timestamps and UUIDs.
        def save_frame(name, frame):
            trace.append(["save", name, frame.label])
            return runner.run_dir / (name + ".png")

        runner._save_screenshot = runner.save_screenshot = save_frame
        try:
            if scenario == "slow_battle_settlement":
                result["scope"] = "BONUS_start_and_settlement"
                flows.Battle(runner)._start_stage("BONUS", task["steps"][0]["options"])
            elif scenario in ("adb_disconnect_during_battle", "game_not_foreground",
                              "hud_not_confirmed", "recovery_exhausted", "map_unverified",
                              "settlement_unverified", "disconnect_after_confirm"):
                result["scope"] = "combat_only"
                if scenario == "game_not_foreground":
                    device.foreground_package = lambda: "other"
                flows.Battle(runner)._combat(task["steps"][0]["options"])
            else:
                result["scope"] = "configured_steps"
                for step in task["steps"]:
                    runner._step(step)
        except flows.SkipTask as exc:
            result.update(status="skipped", reason=str(exc))
        except RuntimeError as exc:
            result.update(status="failed", reason=str(exc), error=type(exc).__name__)
        except AssertionError as exc:
            result.update(status="invalid_fixture", reason=str(exc))
        result["details"] = runner.details
        result["unused"] = list(frames)
    return result


def daily_plans(config, data, flows, runner_type, version):
    """Use each task's first sample unless the preceding task changes its daily route."""
    cfg = copy.deepcopy(config)
    cfg["runtime"].update(run_dir="logs", template_dir="templates")
    daily = data.get("daily_sequences", {}).get(version, {})
    cases = {}
    for task, _, expected, sequence in data["cases"]:
        cases.setdefault(task, (expected, daily.get(task, sequence)))
    results = []
    with tempfile.TemporaryDirectory() as folder:
        base = Path(folder)
        for number in (1, 2):
            trace = []
            runner = runner_type(cfg, base, device=ReplayDevice(trace), log=lambda _: None,
                                 sleep=lambda s: trace.append(["wait", s]),
                                 now=lambda: datetime(2026, 12, 14, 12))
            todo = [r["id"] for r in runner.preview() if r["status"] == "pending"]
            frames = iter([label for task in todo for label in cases[task][1]])
            with virtual_pages(data["pages"], frames, flows, trace):
                result = runner.run()
            if version == "candidate":
                path = base / "logs/runs" / result["run_id"]
                validate = runpy.run_path(str(Path(__file__).with_name("validate_reports.py")))["validate"]
                problem = validate(path, 0)
                if problem:
                    raise ValueError(problem)
                if data["export"]:
                    shutil.copytree(path, Path(data["export"]) / result["run_id"])
            actual = [(r["id"], r["status"]) for r in result["tasks"]]
            if actual != [(key, cases[key][0]) for key in todo] or list(frames):
                raise AssertionError(f"{version} plan {number}: {actual}")
            results.append({
                "status": result["status"], "trace": trace,
                "tasks": [{k: row.get(k) for k in ("id", "status", "message", "details")} for row in result["tasks"]],
                "not_run": sorted((row["id"], row["status"]) for row in result["not_run"]),
                "completed": read(base / "state.json"),
                "attempted": sorted(p.name for p in (base / ".daily-attempts/2026-12-14").iterdir()),
            })
    return results


def config_check(module, path):
    raw = read(path)
    stats = {}
    with tempfile.TemporaryDirectory() as folder:
        saved = Path(folder) / "config.json"
        for case in ("existing", "missing_reset", "missing_frequency", "unknown_fields"):
            value = copy.deepcopy(raw)
            if case == "missing_reset":
                value["runtime"].pop("daily_reset_at", None)
            elif case == "missing_frequency":
                value["tasks"][1].pop("frequency", None)
            elif case == "unknown_fields":
                value.update(scheduler_enabled=False, notifications={})
            saved.write_text(json.dumps(value), encoding="utf-8")
            try:
                loaded = module.load_config(saved)
            except module.ConfigError as exc:
                stats[case] = {"rejected": str(exc)}
                continue
            module.save_config(saved, loaded)
            stats[case] = {
                "removed_fields": sorted(set(value) - set(read(saved))),
                "saved_sha256": hashlib.sha256(saved.read_bytes()).hexdigest(),
                "round_trip": module.load_config(saved) == loaded,
                "daily_reset_at": loaded["runtime"]["daily_reset_at"],
                "signin_frequency": loaded["tasks"][1]["frequency"],
                "launch_wait": loaded["tasks"][0]["steps"][0]["wait"],
            }
    return stats


def screenshot(path, config, flows, runner_type):
    from tiara import timings, ocr

    png = path.read_bytes()
    runner = runner_type(config, path.parent, device=ReplayDevice([], png), log=lambda _: None)
    game = flows.Battle(runner)
    rewards = flows.Rewards(runner)
    timings.reset()
    frame = game._screen()
    hits = ocr.read_text(frame)
    hud = ocr.read_stamina_hud(frame)
    # Compare all text, boxes and confidence without publishing account text.
    digest = hashlib.sha256(json.dumps([[asdict(h) for h in group] for group in (hits, hud)],
                                       sort_keys=True).encode()).hexdigest()
    metrics = timings.snapshot()
    return {
        "sha256": hashlib.sha256(png).hexdigest(), "hits_digest": digest,
        "hits": len(hits), "hud_hits": len(hud), "ocr_calls": metrics["ocr_calls"],
        "ocr_seconds": metrics["ocr_seconds"], "stamina": ocr.stamina(hud),
        "double_stamina": ocr.double_stamina(hud), "combat_hud": game._combat_hud(hits),
        "combat_map": game._combat_map(hits), "result_header": game._result_header(hits),
        "daily_page": rewards._reward_page(hits, "存在感"), "weekly_page": rewards._reward_page(hits, "每周"),
        "mailbox": rewards._mailbox(hits), "refresh_remaining": rewards._refresh_status(hits)[0],
        "login": rewards._login_page(hits),
    }


def worker(root, version, data):
    from tiara import config, ocr
    if version == "baseline":
        from tiara import flows
        from tiara.runner import Runner
        flows.Navigation = flows.Battle = flows.Rewards = flows.Game
        flows.navigation = flows.battle = flows
    else:
        from tiara.tasks import flows
        from tiara.tasks import navigation, battle, parsers
        from tiara.core.errors import SkipTask
        from tiara.execution.runner import ExecutionRunner as Runner
        from types import SimpleNamespace
        flows = SimpleNamespace(__file__=flows.__file__, Navigation=navigation.Navigation,
                                Rewards=flows.Rewards, Battle=battle.Battle, Frame=navigation.Frame,
                                navigation=navigation, battle=battle, SkipTask=SkipTask, parse_cards=parsers.parse_cards)
    for module in (config, flows, ocr, sys.modules[Runner.__module__]):
        if not Path(module.__file__).resolve().is_relative_to(root):
            raise ValueError(f"Incorrect module origin: {module.__file__}")
    cfg = config.load_config(Path(data["config"]))
    tasks = {t["id"]: t for t in cfg["tasks"]}
    if list(tasks) != TASK_IDS or len(cfg["tasks"]) != len(TASK_IDS):
        raise ValueError("Unexpected task order")
    ocr.set_legacy_upscale(cfg["runtime"].get("ocr_legacy_upscale", False))
    cases = {}
    for key, scenario, expected, sequence in data["cases"]:
        cases[key + "/" + scenario] = simulate(root, cfg, tasks[key], data["pages"], scenario, sequence, flows, Runner)
    return {
        "daily_plans": daily_plans(cfg, data, flows, Runner, version),
        "config_check": config_check(config, Path(data["config"])),
        "steps": {key: t["steps"] for key, t in tasks.items()},
        "cards": [asdict(c) for c in flows.parse_cards([ocr.Hit(**h) for h in data["cards"]])],
        "cases": cases,
        "screenshots": {Path(p).name: screenshot(Path(p), cfg, flows, Runner) for p in data["paths"]},
    }


def execute(root, version, data):
    command = [root / "runtime/python.exe", "-E", "-s", "-B", "-X", "utf8", Path(__file__).resolve(),
               "--worker", version, root]
    proc = subprocess.run(command, input=json.dumps(data).encode(), cwd=root,
                          stdout=subprocess.PIPE, timeout=300)
    proc.check_returncode()
    return json.loads(proc.stdout)


def compare(data, old, new):
    differences, rows = [], []

    def mismatch(name, a, b):
        if a != b:
            differences.append({"item": name, "status": "unexplained", "baseline": a, "candidate": b})

    mismatch("steps", old["steps"], new["steps"])
    mismatch("daily_plans", old["daily_plans"], new["daily_plans"])
    mismatch("config_check", old["config_check"], new["config_check"])
    mismatch("cards", old["cards"], new["cards"])
    for name, original in old["screenshots"].items():
        def comparable(values):
            return {k: v for k, v in values.items() if k != "ocr_seconds"}
        mismatch(name, comparable(original), comparable(new["screenshots"][name]))
    for idx, task_id in enumerate(TASK_IDS):
        results = []
        for key, scenario, expected, sequence in data["cases"]:
            if key != task_id:
                continue
            name = key + "/" + scenario
            a, b = old["cases"][name], new["cases"][name]
            mismatch(name, a, b)
            mismatch(name + "/expected", expected, a["status"])
            if a.get("unused"):
                mismatch(name + "/unused", [], a["unused"])
            if key == "festival_event":
                mismatch(name + "/missing", ["home.png", "event_entry.png", "event_claim.png"], a["missing"])
            results.append({"scenario": scenario, "expected": expected, "baseline": a, "candidate": b})
        if not results:
            raise ValueError(f"Missing sample for {task_id}")
        step = next((s for s in new["steps"][task_id] if s["type"] == "game_flow"), {})
        row = {"task_id": task_id, "task_index": idx, "flow": step.get("flow"),
               "status": "mismatch" if any(d["item"].startswith(task_id + "/") for d in differences) else "matched",
               "result": results, "evidence": [f"scenarios.json#/cases/{i}" for i, case in enumerate(data["cases"])
                                              if case[0] == task_id]}
        if idx in PREVIOUS:
            row.update(config=step["options"],
                       precondition={"task_ids": [TASK_IDS[p] for p in PREVIOUS[idx]],
                                     "source": "simulated_plan_1",
                                     "statuses": {r["id"]: r["status"] for r in new["daily_plans"][0]["tasks"]
                                                  if r["id"] in [TASK_IDS[p] for p in PREVIOUS[idx]]},
                                     "first_frame": results[0]["candidate"]["trace"][0]},
                       execution_order={"plan_index": idx, "previous_task_id": TASK_IDS[idx - 1],
                                        "next_task_id": TASK_IDS[idx + 1]})
        rows.append(row)
    return {"task_ids": TASK_IDS, "task_results": rows, "differences": differences,
            "uncovered": [{"task_id": k, "reason": reason, "status": "pending_verification"}
                          for k, reason in data["uncovered"].items()],
            "cards": {"baseline": old["cards"], "candidate": new["cards"]},
            "daily_plans": {"baseline": old["daily_plans"], "candidate": new["daily_plans"]},
            "config_check": {"baseline": old["config_check"], "candidate": new["config_check"]},
            "screenshots": {"baseline": old["screenshots"], "candidate": new["screenshots"]}}


def main():
    parser = argparse.ArgumentParser()
    for name in ("baseline", "candidate", "fixtures", "output"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--captures", action="append", type=Path, default=[])
    parser.add_argument("--export-simulations", type=Path)
    args = parser.parse_args()
    baseline, candidate = args.baseline.resolve(), args.candidate.resolve()
    if baseline == candidate:
        raise ValueError("Two distinct application roots required")
    data = read(args.fixtures / "scenarios.json")
    keys = [(row[0], row[1]) for row in data["cases"]]
    if set(k for k, _ in keys) != set(TASK_IDS) or len(set(keys)) != len(keys):
        raise ValueError("Incomplete or duplicate replay cases")
    folders = [baseline / "logs", *(p.resolve() for p in args.captures)]
    paths = sorted(p for folder in folders for p in folder.glob("*_error.png"))
    if any(not folder.is_dir() for folder in folders) or not paths or len({p.name for p in paths}) != len(paths):
        raise ValueError("Missing or ambiguous capture paths")
    data.update(config=str(baseline / "config.json"),
                export=str(args.export_simulations.resolve()) if args.export_simulations else None,
                cards=read(args.fixtures / "expeditions_fixture.json")["hits"],
                paths=[str(p) for p in paths])
    old = execute(baseline, "baseline", data)
    new = execute(candidate, "candidate", data)
    report = compare(data, old, new)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"{len(TASK_IDS)} tasks, {len(keys)} cases, {len(data['paths'])} captures, "
          f"{len(report['differences'])} differences, {len(report['uncovered'])} pending")
    for item in report["differences"]:
        print(item["item"])
    return int(bool(report["differences"]))


if __name__ == "__main__":
    if sys.argv[1:2] == ["--worker"]:
        with redirect_stdout(sys.stderr):
            output = worker(Path(sys.argv[3]), sys.argv[2], json.load(sys.stdin.buffer))
        sys.stdout.buffer.write(json.dumps(output).encode())
    else:
        raise SystemExit(main())
