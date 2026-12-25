import argparse
import ctypes
import sys
import traceback
from contextlib import contextmanager
from pathlib import Path

from tiara.config import default_config, load_config, save_config
from tiara.execution.runner import ExecutionRunner

TITLE = "蒂亚拉小助手 NEXT"


def application_root():
    return Path(__file__).resolve().parent.parent


def build_parser():
    parser = argparse.ArgumentParser(description="蒂亚拉小助手 NEXT")
    parser.add_argument("-o", action="store_true", dest="unattended", help="运行每日流程并返回退出码")
    return parser


def load_application_config(root):
    path = root / "config.json"
    if path.is_file():
        return load_config(path)
    config = default_config()
    save_config(path, config)
    return config


@contextmanager
def instance(root, activate):
    import msvcrt
    with (root / "assistant.lock").open("a+b") as handle:
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            if activate:
                user = ctypes.windll.user32
                user.FindWindowW.restype = ctypes.c_void_p
                window = user.FindWindowW(None, TITLE)
                if window:
                    user.ShowWindow(ctypes.c_void_p(window), 9)
                    user.SetForegroundWindow(ctypes.c_void_p(window))
            yield False
        else:
            yield True


def say(message):
    if sys.stdout is not None:
        try:
            print(message, flush=True)
        except (OSError, UnicodeError):
            pass


def unattended(root):
    missing = not (root / "config.json").exists()
    config = load_application_config(root)
    if missing:
        say("没有配置文件，已写入默认配置。请先打开界面确认设备和任务。")
        return 1
    result = ExecutionRunner(config, root, entrypoint="-o", log=say).run()
    say(f"运行结束：{result['status']}")
    return int(result["status"] not in ("success", "nothing_to_do"))


def warm_up(config):
    from tiara import ocr
    try:
        ocr.set_legacy_upscale(config["runtime"]["ocr_legacy_upscale"])
        ocr.warm_up()
    except Exception:
        # A subsequent OCR call reports model loading errors in the task context.
        pass


def main(argv=None):
    args, _ = build_parser().parse_known_args(argv)
    root = application_root()
    try:
        with instance(root, not args.unattended) as acquired:
            if not acquired:
                if args.unattended:
                    say("已有蒂亚拉小助手在运行，本次不运行")
                return int(args.unattended)
            if args.unattended:
                return unattended(root)
            from tiara.ui.gui import launch
            try:
                ctypes.windll.shcore.SetProcessDpiAwareness(1)
            except (AttributeError, OSError):
                pass
            config = load_application_config(root)
            launch(config, root, warm_up)
            return 0
    except Exception:
        detail = traceback.format_exc()
        try:
            (root / "logs").mkdir(exist_ok=True)
            with (root / "logs/error.log").open("a", encoding="utf-8") as log:
                log.write(detail)
        except OSError:
            pass
        if args.unattended:
            say(detail)
        else:
            ctypes.windll.user32.MessageBoxW(0, detail[-600:], TITLE, 0x10)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
