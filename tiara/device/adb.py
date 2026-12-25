import io
import json
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path

from PIL import Image

from tiara import timings
from tiara.core.errors import Cancelled


BUNDLED_ADB = Path(__file__).resolve().parents[2] / "platform-tools" / "adb.exe"
OFFLINE_MESSAGES = {
    "error: closed",
    "error: device offline",
    "error: no devices/emulators found",
}


class AdbError(RuntimeError):
    pass


class AdbTransportError(AdbError):
    pass


class AdbInputDenied(AdbError):
    pass


def _hidden():
    return {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}


def resolve_adb(value):
    value = (value or "").strip().strip('"')
    if value.lower() in {"builtin", "内置"}:
        if not BUNDLED_ADB.is_file():
            raise AdbError("内置 ADB 缺失，请指定 adb.exe 的完整路径")
        return str(BUNDLED_ADB)
    if value.lower() in {"adb", "adb.exe"} and BUNDLED_ADB.is_file():
        return str(BUNDLED_ADB)
    path = Path(value)
    if path.is_dir():
        executable = path / "adb.exe"
        if not executable.is_file():
            raise AdbError(f"ADB 文件夹中没有 adb.exe: {value}")
        return str(executable.resolve())
    if os.name == "nt" and not os.path.isabs(value):
        found = shutil.which(value)
        if found:
            return os.path.abspath(found)
    return value


class AdbDevice:
    def __init__(self, emulator):
        self.adb = resolve_adb(emulator.get("adb_path", "builtin"))
        self.auto = emulator["serial"].strip().lower() in {"auto", "自动"}
        self.serial = emulator["serial"].strip()
        self.package = emulator["package"]
        self.emulator_path = emulator.get("executable", "")
        self.emulator_args = emulator.get("arguments", [])
        self.launch_delay = float(emulator.get("launch_delay", 10))
        self.cancel = threading.Event()
        self._owned = None
        self._screencap = ("exec-out", "screencap", "-p")

    def _check(self):
        if self.cancel.is_set():
            raise Cancelled()

    def wait(self, seconds):
        self._check()
        self.cancel.wait(max(0, seconds))
        self._check()

    @staticmethod
    def _budget(limit, deadline):
        if deadline is None:
            return limit
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise AdbError("设备操作已达到总时限")
        return min(limit, remaining)

    def _execute(self, command, timeout):
        start = time.monotonic()
        code = None
        try:
            result = self._communicate(command, timeout)
            code = result.returncode
            return result
        finally:
            if command[0] == self.adb:
                operation = command[3] if command[1] == "-s" else command[1]
                timings.record("adb_completed", operation=operation, return_code=code,
                               duration_ms=round((time.monotonic() - start) * 1000, 3))

    def _communicate(self, command, timeout):
        self._check()
        options = _hidden()
        if os.name == "nt" and command[0] == self.adb:
            options["cwd"] = os.environ.get("SystemRoot", str(Path.cwd()))
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **options)
        deadline = time.monotonic() + timeout
        try:
            while True:
                self._check()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(command, timeout)
                try:
                    output, error = process.communicate(timeout=min(0.1, remaining))
                except subprocess.TimeoutExpired:
                    continue
                self._check()
                return subprocess.CompletedProcess(command, process.returncode, output, error)
        finally:
            if process.poll() is None:
                process.kill()
            process.communicate()

    def _launch_failure(self, exc):
        if isinstance(exc, PermissionError):
            return AdbError(f"ADB 无法执行: {self.adb}。请确认路径指向 adb.exe。原始错误: {exc}")
        return AdbError(f"ADB 执行失败: {self.adb}: {exc}")

    def _run(self, *args, timeout=30, binary=False):
        try:
            result = self._execute([self.adb, "-s", self.serial, *args], timeout)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise self._launch_failure(exc) from exc
        if result.returncode:
            message = (result.stderr or result.stdout).decode("utf-8", errors="replace").strip()
            status = message.lower()
            # 冷启动 ADB 时，get-state 的设备错误前面可能还有服务启动提示。
            if args == ("get-state",) and status.startswith("* daemon "):
                lines = status.splitlines()
                if all(line.startswith("* daemon ") for line in lines[:-1]):
                    status = lines[-1]
            transport = status in OFFLINE_MESSAGES | {
                f"error: device '{self.serial.lower()}' not found"
            }
            error_type = AdbTransportError if transport else AdbError
            raise error_type(f"ADB 返回错误: {message}")
        return result.stdout if binary else result.stdout.decode("utf-8", errors="replace").strip()

    def connect(self, *, rediscover=True, deadline=None):
        if rediscover and self.auto:
            self._use_mumu_address(deadline)
            if self.serial.lower() in ("auto", "自动"):
                self.serial = self._detect(deadline)
        detail = ""
        if ":" in self.serial:
            try:
                result = self._execute([self.adb, "connect", self.serial], self._budget(15, deadline))
                message = (result.stdout + result.stderr).decode("utf-8", "replace").strip()
                if message:
                    detail = f"；连接响应: {message}"
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise self._launch_failure(exc) from exc
        for attempt in range(4):
            self._check()
            try:
                state = self._run("get-state", timeout=self._budget(5, deadline))
                if state == "device":
                    return
                error = AdbTransportError if state == "offline" else AdbError
                raise error(f"设备未就绪: {self.serial} ({state})")
            except AdbError as exc:
                if (attempt == 0 and rediscover and deadline is None and isinstance(exc, AdbTransportError)
                        and self._ldplayer_stopped()):
                    raise
                if attempt == 3:
                    raise type(exc)(f"无法连接设备 {self.serial}: {exc}{detail}") from exc
                self.wait(self._budget(0.5 * (attempt + 1), deadline))

    def _ldplayer_stopped(self):
        """只在默认雷电实例明确停机时省去首次连接的退避等待。"""
        player = Path(self.emulator_path).expanduser()
        if (self.auto or self.serial != "emulator-5554" or self.emulator_args
                or player.name.lower() != "dnplayer.exe"):
            return False
        console = player.with_name("ldconsole.exe")
        try:
            result = self._execute([str(console), "list2"], 1)
        except (OSError, subprocess.TimeoutExpired):
            return False
        rows = result.stdout.strip().splitlines()
        if result.returncode or len(rows) != 1:
            return False
        fields = rows[0].split(b",")
        return (len(fields) in (7, 10) and fields[0] == b"0"
                and fields[4:7] == [b"0", b"-1", b"-1"])

    def _use_mumu_address(self, deadline):
        executable = Path(self.emulator_path)
        if executable.name.lower() != "mumumanager.exe":
            return
        args = self.emulator_args
        for i, arg in enumerate(args):
            if arg.startswith("--vmindex="):
                index = arg.partition("=")[2]
                break
            if arg in ("-v", "--vmindex"):
                index = args[i + 1] if i + 1 < len(args) else ""
                break
        else:
            return
        if not index.isdigit():
            raise AdbError("MuMu 实例编号无效")
        try:
            result = self._execute([str(executable), "info", "-v", index], self._budget(10, deadline))
            if result.returncode:
                raise AdbError(f"无法确认 MuMu 实例 {index}，未选择其他设备")
            info = json.loads(result.stdout.decode("utf-8-sig"))
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            raise AdbError(f"无法读取 MuMu 实例 {index} 的设备信息") from exc
        if not isinstance(info, dict) or str(info.get("index")) != index:
            raise AdbError(f"MuMu 返回的实例与配置 {index} 不符")
        if any(info.get(flag) is False for flag in ("is_process_started", "is_android_started")):
            raise AdbTransportError(f"MuMu 实例 {index} 尚未启动完成")
        host = info.get("adb_host_ip", "127.0.0.1")
        port = info.get("adb_port")
        if host not in ("127.0.0.1", "localhost") or type(port) is not int or not 0 < port < 65536:
            raise AdbError(f"MuMu 实例 {index} 未提供有效的本地 ADB 地址")
        self.serial = f"{host}:{port}"

    def _detect(self, deadline):
        try:
            result = self._execute([self.adb, "devices"], self._budget(15, deadline))
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise self._launch_failure(exc) from exc
        if result.returncode:
            raise AdbError(result.stderr.decode("utf-8", errors="replace").strip())
        devices = []
        for line in result.stdout.decode("utf-8", errors="replace").splitlines():
            fields = line.split()
            if len(fields) >= 2 and fields[1] == "device" and fields[0].startswith(("127.0.0.1:", "localhost:", "emulator-")):
                devices.append(fields[0])
        if len(devices) == 1:
            return devices[0]
        if devices:
            raise AdbError("检测到多个模拟器，请填写要使用的设备地址: " + "、".join(devices))
        raise AdbTransportError("未检测到已连接的模拟器")

    def wait_until_ready(self, timeout=120):
        deadline = time.monotonic() + timeout
        last_error = None
        while time.monotonic() < deadline:
            try:
                self.connect(deadline=deadline)
                if self._manager_ready(deadline):
                    return
                last_error = "Android 包管理器尚未就绪"
            except AdbError as exc:
                last_error = str(exc)
            self.wait(min(2, max(0, deadline - time.monotonic())))
        raise AdbError(f"模拟器启动超时: {last_error}")

    def _manager_ready(self, deadline=None):
        output = self._run("shell", "pm", "path", "android", timeout=self._budget(5, deadline))
        return any(line.startswith("package:") for line in output.splitlines())

    def installed(self):
        output = self._run("shell", "pm", "path", self.package)
        if any(line.startswith("package:") for line in output.splitlines()):
            return True
        if not self._manager_ready():
            raise AdbError("Android 包管理器尚未就绪，无法确认游戏安装状态")
        return False

    def _restore_transport(self, deadline, attempt):
        timings.record("recovery_started", kind="transport", attempt=attempt)
        restored = False
        try:
            timeout = self._budget(5, deadline)
            if ":" in self.serial:
                self._execute([self.adb, "disconnect", self.serial], timeout)
            else:
                self._run("reconnect", timeout=timeout)
            self.connect(rediscover=False, deadline=deadline)
            restored = True
        finally:
            timings.record("recovery_finished", kind="transport", attempt=attempt, success=restored)

    def screen(self, *, recover_transport=True):
        errors = []
        transport_failed = False
        reset = False
        preferred = self._screencap
        alternatives = (preferred, ("shell", "-T", "screencap", "-p"), preferred)
        deadline = time.monotonic() + 30
        recoveries = 0
        for command in alternatives:
            self._check()
            if time.monotonic() >= deadline:
                break
            try:
                if reset:
                    recoveries += 1
                    self._restore_transport(deadline, recoveries)
                    reset = False
                data = self._run(*command, timeout=self._budget(10, deadline), binary=True)
                validate_png(data)
                self._screencap = command
                return data
            except (AdbError, OSError, subprocess.TimeoutExpired) as exc:
                if isinstance(exc, AdbTransportError):
                    if not recover_transport:
                        raise
                    transport_failed = True
                    reset = True
                errors.append(str(exc))
        error_type = AdbTransportError if transport_failed else AdbError
        raise error_type(f"模拟器截图失败（{self.serial}），限定次数和时间内未恢复。详情: {'；'.join(errors)}")

    def size(self):
        with Image.open(io.BytesIO(self.screen())) as image:
            return image.size

    def tap(self, x, y):
        self._input("点按", "tap", str(x), str(y))

    def swipe(self, x1, y1, x2, y2, duration_ms=400):
        self._input("滑动/长按", "swipe", str(x1), str(y1), str(x2), str(y2), str(duration_ms))

    def key(self, code):
        self._input("按键", "keyevent", str(code))

    def _input(self, action, *args):
        try:
            self._run("shell", "input", *args)
        except AdbError as exc:
            if "INJECT_EVENTS" not in str(exc):
                raise
            raise AdbInputDenied(f"模拟器拒绝{action}输入（INJECT_EVENTS）: {exc}") from exc

    def foreground_package(self):
        output = self._run("shell", "dumpsys", "activity", "activities")
        match = re.search(
            r"(?:topResumedActivity|mResumedActivity|ResumedActivity)[:=]\s*ActivityRecord\{[^\n]*?\bu\d+\s+([\w.]+)/",
            output,
        )
        return match.group(1) if match else None

    def launch_game(self):
        intent = (
            "-a",
            "android.intent.action.MAIN",
            "-c",
            "android.intent.category.LAUNCHER",
        )
        component_pattern = re.compile(re.escape(self.package) + r"/[\w.$]+")
        errors = []
        for resolver in (("cmd", "package"), ("pm",)):
            try:
                listing = self._run("shell", *resolver, "resolve-activity", "--brief", *intent, "-p", self.package)
                components = [line.strip() for line in listing.splitlines() if component_pattern.fullmatch(line.strip())]
                if not components:
                    errors.append(f"{' '.join(resolver)}: {listing}")
                    continue
                result = self._run("shell", "am", "start", *intent, "-n", components[-1])
                if not re.search(r"(?im)^\s*(?:error|exception|securityexception)\b", result):
                    return
                errors.append(result)
            except AdbError as exc:
                errors.append(str(exc))
        try:
            output = self._run("shell", "monkey", "-p", self.package, "-c", intent[-1], "1")
            if re.search(r"(?i)monkey aborted|no activities found|inaccessible or not found", output):
                raise AdbError(output)
        except AdbError as exc:
            errors.append(str(exc))
            raise AdbError(f"无法启动游戏 {self.package}，请确认游戏已安装且包名与渠道一致。"
                           + " 启动详情: " + "；".join(errors)) from exc

    def start_emulator(self):
        self._check()
        if not self.emulator_path:
            return
        path = Path(self.emulator_path).expanduser()
        if not path.is_file():
            raise AdbError(f"模拟器程序不存在: {path}")
        self._owned = subprocess.Popen([str(path), *self.emulator_args], cwd=str(path.parent), **_hidden())
        self.wait(self.launch_delay)

    def owns_live_emulator(self):
        return self._owned is not None and self._owned.poll() is None

    def stop_emulator(self):
        process = self._owned
        if process is None or process.poll() is not None:
            return
        player = Path(self.emulator_path).expanduser().resolve()
        console = player.with_name("ldconsole.exe")
        if player.name.lower() == "dnplayer.exe" and console.is_file():
            options = dict(cwd=player.parent, check=True, capture_output=True, **_hidden())
            try:
                result = subprocess.run([str(console), "list2"], timeout=4, **options)
                index = _ldplayer_index(result.stdout, process.pid)
                if index is not None and process.poll() is None:
                    subprocess.run([str(console), "quit", "--index", str(index)], timeout=8, **options)
                    process.wait(timeout=10)
                    return
            except (OSError, subprocess.SubprocessError):
                pass
        if process.poll() is not None:
            return
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def _ldplayer_index(listing, pid):
    instances = {}
    for line in listing.splitlines():
        if not line.strip():
            continue
        fields = [f.strip() for f in line.split(b",")]
        if len(fields) not in (7, 10) or not fields[0].isdigit() or fields[4] not in (b"0", b"1"):
            return None
        try:
            index, process = int(fields[0]), int(fields[5])
        except ValueError:
            return None
        if index in instances:
            return None
        instances[index] = process
    matches = [k for k, v in instances.items() if v == pid]
    return matches[0] if len(matches) == 1 else None


def validate_png(data):
    try:
        if not data.startswith(b"\x89PNG\r\n\x1a\n"):
            raise ValueError("不是 PNG 数据")
        with Image.open(io.BytesIO(data)) as screenshot:
            screenshot.verify()
    except (OSError, ValueError, SyntaxError) as exc:
        raise AdbError(f"模拟器截图无效或不完整: {exc}") from exc
