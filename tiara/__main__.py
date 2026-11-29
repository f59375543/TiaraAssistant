"""程序入口：单实例、崩溃日志、启动界面。双击「蒂亚拉小助手.exe」运行到这里。"""
from __future__ import annotations

import ctypes
import sys
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TITLE = "蒂亚拉小助手 NEXT"
_LOCK = None


def _warm_up(config: dict) -> None:
    """在后台加载文字识别模型。加载失败不在这里处理：运行时会给出同样的错误。"""
    from . import ocr
    try:
        ocr.set_legacy_upscale(config["runtime"].get("ocr_legacy_upscale", False))
        ocr.warm_up()
    except Exception:
        pass


def single_instance() -> bool:
    """同一个安装目录只开一个窗口；重复启动时把已有窗口调到前面。"""
    global _LOCK
    import msvcrt
    _LOCK = (ROOT / "assistant.lock").open("a+b")
    try:
        msvcrt.locking(_LOCK.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        _LOCK.close()
        user32 = ctypes.windll.user32
        window = user32.FindWindowW(None, TITLE)
        if window:
            user32.ShowWindow(window, 9)  # SW_RESTORE
            user32.SetForegroundWindow(window)
        return False
    return True  # 文件句柄一直握在手里，进程退出时操作系统才释放这把锁


def main() -> int:
    from . import log_error
    from .config import default_config, save_config
    if not single_instance():
        return 0
    # pythonw 没有控制台，标准输出和标准错误不存在；把未捕获的异常写进 logs/error.log。
    (ROOT / "logs").mkdir(exist_ok=True)
    sys.stdout = sys.stderr = (ROOT / "logs" / "error.log").open("a", encoding="utf-8", buffering=1)
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)  # 文字按屏幕缩放比例显示，保持清晰
    except (AttributeError, OSError):
        pass
    config_path = ROOT / "config.json"
    if not config_path.exists():
        save_config(config_path, default_config())
    import tkinter as tk

    from . import gui
    root = tk.Tk()
    app = gui.App(root, ROOT)
    started = app.load()
    if started:
        # 预热文字识别模型：在后台线程里加载，不拖慢出窗口，第一个任务也不用等。
        # 不用守护线程：窗口刚打开就被关掉时，解释器会等模型加载完再退出，不会在加载途中被强行终止。
        threading.Thread(target=_warm_up, args=(app.config,)).start()
        root.mainloop()
    else:
        root.destroy()
    return 0 if started else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except BaseException:
        from . import log_error
        log_error("启动失败")
        import traceback
        ctypes.windll.user32.MessageBoxW(0, "助手启动失败：\n\n" + traceback.format_exc().strip()[-600:], TITLE, 0x10)
        raise SystemExit(1)
