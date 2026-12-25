from typing import Protocol


class Device(Protocol):
    serial: str
    package: str

    def connect(self, *, rediscover: bool = True, deadline: float | None = None):
        ...

    def installed(self):
        ...

    def screen(self, *, recover_transport: bool = True):
        ...

    def size(self):
        ...

    def tap(self, x: int, y: int):
        ...

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration_ms: int = 400):
        ...

    def key(self, code: int):
        ...

    def launch_game(self):
        ...
