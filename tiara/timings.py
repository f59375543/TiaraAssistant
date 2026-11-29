"""一轮运行在观察（截图、文字识别）上花了多少次、多少秒。只是记录，永远不影响运行。"""
import threading

_lock = threading.Lock()
_counts = {"screenshot": 0, "ocr": 0}
_seconds = {"screenshot": 0.0, "ocr": 0.0}


def add(kind: str, seconds: float) -> None:
    with _lock:
        _counts[kind] += 1
        _seconds[kind] += max(0.0, seconds)


def reset() -> None:
    with _lock:
        for kind in _counts:
            _counts[kind] = 0
            _seconds[kind] = 0.0


def snapshot() -> dict[str, float]:
    with _lock:
        return ({f"{kind}_calls": _counts[kind] for kind in _counts}
                | {f"{kind}_seconds": round(_seconds[kind], 3) for kind in _seconds})
