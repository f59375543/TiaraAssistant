import json
from pathlib import Path

from tiara.core.events import Event
from tiara.execution.reports import write_json


class RunLog:
    def __init__(self, directory, run_id, warn=print):
        self.directory = Path(directory)
        self.run_id = run_id
        self.events_path = self.directory / "events.jsonl"
        self.metrics_path = self.directory / "metrics.json"
        self.run_path = self.directory / "run.json"
        self.errors = []
        self.warn = warn
        self.write(self.metrics_path, {})

    def failed(self, path, exc):
        message = f"{self.run_id} 写入失败 {path}: {exc}"
        if message in self.errors:
            return
        self.errors.append(message)
        try:
            with (self.directory.parent.parent / "error.log").open("a", encoding="utf-8") as stream:
                stream.write(message + "\n")
        except OSError:
            try:
                self.warn(message)
            except Exception:
                pass

    def emit(self, event: Event):
        if event.run_id != self.run_id:
            raise ValueError("事件 run_id 与运行目录不一致")
        try:
            with self.events_path.open("a", encoding="utf-8", newline="\n") as handle:
                handle.write(json.dumps(event.as_dict(), ensure_ascii=False) + "\n")
                handle.flush()
        except (OSError, TypeError, ValueError) as exc:
            self.failed(self.events_path, exc)

    def write(self, path, value):
        try:
            write_json(path, value)
        except (OSError, TypeError, ValueError) as exc:
            self.failed(path, exc)

    def write_run(self, value):
        self.write(self.run_path, value)
