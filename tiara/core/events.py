from dataclasses import dataclass, field
from datetime import datetime
from typing import Any


@dataclass(frozen=True)
class Event:
    run_id: str
    event: str
    timestamp: datetime
    task_id: str | None = None
    task_index: int | None = None
    step_index: int | None = None
    data: dict[str, Any] = field(default_factory=dict)

    def as_dict(self):
        value = {
            "run_id": self.run_id,
            "event": self.event,
            "timestamp": self.timestamp.isoformat(timespec="milliseconds"),
        }
        for key, item in (
            ("task_id", self.task_id),
            ("task_index", self.task_index),
            ("step_index", self.step_index),
        ):
            if item is not None:
                value[key] = item
        value.update(self.data)
        return value
