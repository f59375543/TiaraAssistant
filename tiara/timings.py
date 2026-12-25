"""Record observation timing without affecting task behavior."""

import threading
from contextlib import contextmanager
from contextvars import ContextVar


_lock = threading.Lock()
_counts = {"screenshot": 0, "ocr": 0}
_seconds = {"screenshot": 0.0, "ocr": 0.0}
_listener = ContextVar("observer", default=None)


@contextmanager
def observe(listener):
    token = _listener.set(listener)
    try:
        yield
    finally:
        _listener.reset(token)


def record(name, **fields):
    listener = _listener.get()
    if listener is not None:
        listener(name, **fields)


def add(kind: str, seconds: float) -> None:
    with _lock:
        _counts[kind] += 1
        _seconds[kind] += max(0.0, seconds)
    record("ocr_completed" if kind == "ocr" else "observation_completed",
           kind=kind, duration_ms=round(seconds * 1000, 3))


def reset() -> None:
    with _lock:
        for kind in _counts:
            _counts[kind] = 0
            _seconds[kind] = 0.0


def snapshot() -> dict[str, float]:
    with _lock:
        return (
            {f"{kind}_calls": _counts[kind] for kind in _counts}
            | {f"{kind}_seconds": round(_seconds[kind], 3) for kind in _seconds}
        )
