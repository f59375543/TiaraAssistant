"""蒂亚拉小助手 NEXT：崩坏学园2 每日任务自动化。"""
from __future__ import annotations

__version__ = "1.0"


def log_error(source: str = "未处理的异常") -> None:
    """把当前异常的堆栈追加到 logs/error.log；没有控制台窗口时这是唯一的出错线索。"""
    import traceback
    from datetime import datetime
    from pathlib import Path

    try:
        folder = Path(__file__).resolve().parents[1] / "logs"
        folder.mkdir(exist_ok=True)
        with (folder / "error.log").open("a", encoding="utf-8") as handle:
            handle.write(f"\n===== {datetime.now():%Y-%m-%d %H:%M:%S} {source} =====\n{traceback.format_exc()}")
    except OSError:
        pass
