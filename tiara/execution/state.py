from datetime import date, timedelta
from pathlib import Path

from .reports import write_json


KEEP_DAYS = 45


class StateStore:
    def __init__(self, base, log=print):
        self.base = Path(base).resolve()
        self.log = log
        self.state_path = self.base / "state.json"
        self.attempts = self.base / ".daily-attempts"

    def load(self):
        try:
            import json

            state = json.loads(self.state_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            raise RuntimeError(f"无法读取执行记录 {self.state_path}: {exc}") from exc
        if not isinstance(state, dict) or any(
            not isinstance(ids, list) or not all(isinstance(item, str) for item in ids)
            for ids in state.values()
        ):
            raise RuntimeError(f"执行记录格式错误: {self.state_path}")
        return state

    def attempt_path(self, task_id, day):
        return self.attempts / day.isoformat() / task_id

    def mark_done(self, task_id, day, today=None):
        state = self.load()
        state.setdefault(day.isoformat(), [])
        if task_id in state[day.isoformat()]:
            return
        state[day.isoformat()].append(task_id)
        today = today or day
        oldest = (today - timedelta(days=KEEP_DAYS)).isoformat()
        for key in list(state):
            if key < oldest:
                del state[key]
        write_json(self.state_path, state)

    def claim_attempt(self, task_id, day):
        if task_id in self.load().get(day.isoformat(), []):
            return False
        marker = self.attempt_path(task_id, day)
        marker.parent.mkdir(parents=True, exist_ok=True)
        try:
            marker.touch(exist_ok=False)
        except FileExistsError:
            return False
        return True

    def prune_attempts(self, today):
        root = self.attempts
        if not root.is_dir() or root.resolve() != root:
            return
        cutoff = today - timedelta(days=KEEP_DAYS)
        for folder in root.iterdir():
            try:
                stamp = date.fromisoformat(folder.name)
                if (
                    stamp >= cutoff
                    or folder.name != stamp.isoformat()
                    or folder.resolve() != folder
                    or not folder.is_dir()
                ):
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

    def reset(self, day):
        import tempfile

        state = self.load()
        completed = set(state.pop(day.isoformat(), []))
        folder = self.attempts / day.isoformat()
        if not folder.is_dir():
            if completed:
                write_json(self.state_path, state)
            return len(completed)
        with tempfile.TemporaryDirectory(prefix=".reset-", dir=folder.parent) as temporary:
            staged = Path(temporary) / day.isoformat()
            folder.rename(staged)
            try:
                attempted = {marker.name for marker in staged.iterdir()}
                if completed:
                    write_json(self.state_path, state)
            except Exception:
                staged.rename(folder)
                raise
        return len(completed | attempted)
