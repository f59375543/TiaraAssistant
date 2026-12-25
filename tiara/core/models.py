from dataclasses import dataclass


RUN_STATUSES = ("success", "partial", "failed", "cancelled", "nothing_to_do")


@dataclass(frozen=True)
class TaskPlan:
    task_id: str
    task_index: int
    name: str
    enabled: bool
    frequency: str
    schedule: dict
    steps: list[dict]
    required: bool = False

    @classmethod
    def from_config(cls, task_index: int, task: dict):
        return cls(
            task_id=task["id"],
            task_index=task_index,
            name=task["name"],
            enabled=task["enabled"],
            frequency=task["frequency"],
            schedule=task["schedule"],
            steps=task["steps"],
            required=task.get("required", False),
        )
