"""程序入口：单实例、崩溃日志、启动界面。双击「蒂亚拉小助手.exe」运行到这里。

带 -o 参数启动时不建窗口，跑完一轮今日任务就退出，供千机链、任务计划程序这类工具无人值守地调用：
日志逐行写到标准输出，退出码 0 表示成功或今天没有待执行的任务。
"""
from __future__ import annotations

import ctypes
import sys
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TITLE = "蒂亚拉小助手 NEXT"
AUTO_RUN = "-o"
_LOCK = None


def _warm_up(config: dict) -> None:
    """在后台加载文字识别模型。加载失败不在这里处理：运行时会给出同样的错误。"""
    from . import ocr
    try:
        ocr.set_legacy_upscale(config["runtime"].get("ocr_legacy_upscale", False))
        ocr.warm_up()
    except Exception:
        pass


def _say(line: str) -> None:
    """无人值守时的日志：逐行写到标准输出。没有输出流（直接用 pythonw 启动）或输出断了都不影响运行。"""
    try:
        print(line, flush=True)  # 另一头可能接着管道在逐行读，不等缓冲区满
    except OSError:
        pass


def single_instance(activate: bool = True) -> bool:
    """同一个安装目录只开一个窗口；重复启动时把已有窗口调到前面（activate=False 时不调）。"""
    global _LOCK
    import msvcrt
    _LOCK = (ROOT / "assistant.lock").open("a+b")
    try:
        msvcrt.locking(_LOCK.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        _LOCK.close()
        if activate:
            user32 = ctypes.windll.user32
            window = user32.FindWindowW(None, TITLE)
            if window:
                user32.ShowWindow(window, 9)  # SW_RESTORE
                user32.SetForegroundWindow(window)
        return False
    return True  # 文件句柄一直握在手里，进程退出时操作系统才释放这把锁


def run_automatically() -> int:
    """无人值守运行：不建窗口，直接跑一轮今日任务，和界面上点“运行今日任务”是同一个引擎。"""
    from .config import ConfigError, default_config, load_config, save_config
    from .runner import Runner
    config_path = ROOT / "config.json"
    try:
        if not config_path.exists():
            save_config(config_path, default_config())  # 和界面入口一样先留一份默认配置
            _say("没有配置文件，已写入默认配置；请先打开界面确认设备和任务，再用 -o 运行")
            return 1
        result = Runner(load_config(config_path), ROOT, log=_say).run()
    except (ConfigError, OSError, RuntimeError, ValueError) as exc:  # 配置读不出来、运行锁被占用等
        _say(f"运行失败：{exc}")
        return 1
    _say(f"运行结束：{result['status']}")
    return 0 if result["status"] in ("success", "nothing_to_do") else 1


def main() -> int:
    from . import log_error
    from .config import default_config, save_config
    automatic = AUTO_RUN in sys.argv[1:]
    if not single_instance(activate=not automatic):
        if automatic:
            _say("已有蒂亚拉小助手在运行，本次不运行")
            return 1
        return 0
    if automatic:
        return run_automatically()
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


def cli() -> None:
    """命令行入口：没被接住的异常在这里报告。"""
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except BaseException:
        from . import log_error
        log_error("启动失败")
        import traceback
        if AUTO_RUN in sys.argv[1:]:
            _say(traceback.format_exc())  # 没人守着，弹窗没人点，会把这一步一直卡到超时
        else:
            ctypes.windll.user32.MessageBoxW(0, "助手启动失败：\n\n" + traceback.format_exc().strip()[-600:], TITLE, 0x10)
        raise SystemExit(1)


if __name__ == "__main__":
    cli()
