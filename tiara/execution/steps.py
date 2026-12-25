from tiara.core.errors import BreakRepeat, SkipTask


class StepExecutor:
    """Run generic steps against a task context supplied by the application service."""

    def __init__(self, context):
        self.context = context

    def run(self, steps, path=()):
        for index, step in enumerate(steps):
            self.context.check_cancel()
            with self.context.step_scope(step, path + (index,)):
                self.run_step(step, path + (index,))
            if not path and len(steps) > 1:
                self.context.details["steps"]["completed"] += 1

    def run_step(self, step, path=()):
        kind = step["type"]
        if kind == "launch_game":
            self.context.launch_game()
            self.context.sleep(float(step.get("wait", 15)))
        elif kind == "sleep":
            self.context.sleep(float(step["seconds"]))
        elif kind == "key":
            self.context.key(int(step.get("code", 4)))
        elif kind == "tap":
            self.context.tap_ratio(step["x"], step["y"])
            self.context.sleep(float(step.get("wait", 0.5)))
        elif kind == "swipe":
            self.context.swipe_ratio(
                step["x1"],
                step["y1"],
                step["x2"],
                step["y2"],
                int(step.get("duration_ms", 400)),
            )
            self.context.sleep(float(step.get("wait", 0.5)))
        elif kind == "screenshot":
            self.context.save_screenshot(step.get("name", "manual"))
        elif kind == "game_flow":
            self.context.run_flow(step)
        elif kind == "repeat":
            for iteration in range(step["times"]):
                try:
                    self.run(step["steps"], path + ("steps", iteration))
                except BreakRepeat:
                    break
        elif kind == "if_image":
            found = self.context.wait_image(step)
            branch = "then" if found else "else"
            self.run(step.get(branch, []), path + (branch,))
        else:
            found = self.context.wait_image(step)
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
                self.context.tap_image(x, y, step, score)
